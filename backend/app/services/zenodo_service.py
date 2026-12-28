"""
Zenodo DOI minting service for data releases.

Integrates with the Zenodo REST API to:
- Create depositions with metadata
- Upload data export files
- Publish depositions to mint DOIs
"""

import asyncio
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import httpx

from app.core.logging import get_logger
from app.core.retry_utils import RetryableHTTPClient, RetryConfig

logger = get_logger(__name__)

# Retry config for Zenodo API (rate limits + transient errors)
ZENODO_RETRY_CONFIG = RetryConfig(
    max_retries=3,
    initial_delay=2.0,
    max_delay=30.0,
    retry_on_status_codes=(429, 500, 502, 503, 504),
)


# Waits before asking for the state of a deposition whose publishing got no clear answer
PUBLISH_CHECK_DELAYS = (0, 5, 10, 20)


class MintOutcomeUnknownError(Exception):
    """Publishing a deposition was requested, and Zenodo may have done it or still do it."""


class PublishRejectedError(ValueError):
    """Zenodo refused to publish a deposition."""


async def _iter_file(file_path: Path, chunk_size: int = 65536) -> AsyncIterator[bytes]:
    """Stream a file in chunks off the event loop."""
    with open(file_path, "rb") as f:
        while chunk := await asyncio.to_thread(f.read, chunk_size):
            yield chunk


class _AsyncFileStream:
    """Re-iterable async file stream so RetryableHTTPClient retries read from byte 0."""

    def __init__(self, file_path: Path, chunk_size: int = 65536):
        self._file_path = file_path
        self._chunk_size = chunk_size

    async def __aiter__(self) -> AsyncIterator[bytes]:
        async for chunk in _iter_file(self._file_path, self._chunk_size):
            yield chunk


class ZenodoService:
    """
    Service for minting DOIs via the Zenodo API.

    Supports both sandbox (testing) and production (real DOIs) modes.
    Uses the project's RetryableHTTPClient for resilient HTTP calls.
    """

    def __init__(
        self,
        api_token: str,
        sandbox: bool = True,
        community: str | None = None,
    ):
        if not api_token:
            raise ValueError("Zenodo API token is required")

        self._token = api_token
        self.sandbox = sandbox
        self.community = community
        self.base_url = "https://sandbox.zenodo.org/api" if sandbox else "https://zenodo.org/api"
        self._client = RetryableHTTPClient(
            client=httpx.AsyncClient(timeout=120.0),
            retry_config=ZENODO_RETRY_CONFIG,
        )

    def _auth_headers(self) -> dict[str, str]:
        """Return authorization headers."""
        return {"Authorization": f"Bearer {self._token}"}

    @staticmethod
    def _error_detail(response: httpx.Response) -> str:
        """Safely extract an error message from JSON or non-JSON responses."""
        if not response.content:
            return "Unknown error"
        try:
            body = response.json()
            if isinstance(body, dict) and body.get("message"):
                return str(body["message"])
            return str(body)[:200]
        except ValueError:
            return response.text[:200] or "Unknown error"

    async def _post(self, url: str, retry: bool = True, **kwargs: Any) -> httpx.Response:
        """POST request with auth headers and, unless told otherwise, retry."""
        headers = {**self._auth_headers(), **kwargs.pop("headers", {})}
        if not retry:
            return await self._client.client.post(url, headers=headers, **kwargs)
        try:
            return await self._client.post(url, headers=headers, **kwargs)
        except httpx.HTTPStatusError as e:
            return e.response

    async def _get(self, url: str) -> httpx.Response:
        """GET request with auth headers and retry."""
        try:
            return await self._client.get(url, headers=self._auth_headers())
        except httpx.HTTPStatusError as e:
            return e.response

    async def _put_file(self, url: str, file_path: Path) -> httpx.Response:
        """PUT file upload with auth headers, retry, and streaming."""
        headers = {
            **self._auth_headers(),
            "Content-Type": "application/octet-stream",
            "Content-Length": str(file_path.stat().st_size),
        }
        try:
            return await self._client.put(url, headers=headers, content=_AsyncFileStream(file_path))
        except httpx.HTTPStatusError as e:
            return e.response

    def _metadata(
        self,
        title: str,
        description: str,
        version: str,
        creators: list[dict[str, str]],
        keywords: list[str],
    ) -> dict[str, Any]:
        """Deposition metadata of a release"""
        metadata: dict[str, Any] = {
            "title": title,
            "upload_type": "dataset",
            "description": description,
            "version": version,
            "creators": creators,
            "keywords": keywords,
            "access_right": "open",
            "license": "MIT",
        }
        if self.community:
            metadata["communities"] = [{"identifier": self.community}]
        return metadata

    async def get_deposition(self, deposition_id: int) -> dict[str, Any] | None:
        """
        Current state of a deposition.

        Args:
            deposition_id: ID from create_deposition

        Returns:
            None if it no longer exists, else a dict with "id", "submitted" (its DOI is
            minted), "doi" (None unless submitted), "doi_url", "record_url" and "bucket_url"

        Raises:
            ValueError: On API error
        """
        response = await self._get(f"{self.base_url}/deposit/depositions/{deposition_id}")
        if response.status_code in (404, 410):
            return None
        if response.status_code != 200:
            raise ValueError(
                f"Zenodo API error {response.status_code}: {self._error_detail(response)}"
            )
        data = response.json()
        submitted = bool(data["submitted"])
        doi = data["doi"] if submitted else None
        links = data.get("links", {})
        return {
            "id": data["id"],
            "submitted": submitted,
            "doi": doi,
            "doi_url": data.get("doi_url") or f"https://doi.org/{doi}" if submitted else None,
            "record_url": links.get("record_html") or links.get("html"),
            "bucket_url": links.get("bucket"),
        }

    async def create_deposition(
        self,
        title: str,
        description: str,
        version: str,
        creators: list[dict[str, str]],
        keywords: list[str],
    ) -> dict[str, Any]:
        """
        Create a new Zenodo deposition (draft record).

        Args:
            title: Record title
            description: HTML description
            version: Version string
            creators: List of {"name": "Last, First", "orcid": "...", "affiliation": "..."}
            keywords: List of keyword strings

        Returns:
            dict with "id", "doi" (pre-reserved), and "bucket_url"

        Raises:
            ValueError: On API error
        """
        metadata = self._metadata(title, description, version, creators, keywords)

        logger.sync_info(
            "Creating Zenodo deposition",
            title=title,
            version=version,
            sandbox=self.sandbox,
        )

        response = await self._post(
            f"{self.base_url}/deposit/depositions",
            json={"metadata": metadata},
        )

        if response.status_code != 201:
            raise ValueError(
                f"Zenodo API error {response.status_code}: {self._error_detail(response)}"
            )

        data = response.json()
        result = {
            "id": data["id"],
            "doi": data["metadata"]["prereserve_doi"]["doi"],
            "bucket_url": data["links"]["bucket"],
        }

        logger.sync_info(
            "Zenodo deposition created",
            deposition_id=result["id"],
            pre_reserved_doi=result["doi"],
        )

        return result

    async def upload_file(
        self,
        bucket_url: str,
        file_path: Path,
    ) -> dict[str, Any]:
        """
        Upload a file to a Zenodo deposition bucket.

        Args:
            bucket_url: Bucket URL from create_deposition result
            file_path: Path to file to upload

        Returns:
            dict with "key" (filename) and "checksum"

        Raises:
            ValueError: On API error or missing file
        """
        if not file_path.exists():
            raise ValueError(f"Export file not found: {file_path}")

        filename = file_path.name
        upload_url = f"{bucket_url}/{filename}"

        logger.sync_info(
            "Uploading file to Zenodo",
            filename=filename,
            file_size_bytes=file_path.stat().st_size,
        )

        response = await self._put_file(upload_url, file_path)

        if response.status_code not in (200, 201):
            raise ValueError(f"Zenodo upload error {response.status_code}: {response.text[:200]}")

        data: dict[str, Any] = response.json()
        logger.sync_info("File uploaded to Zenodo", filename=data.get("key"))
        return data

    async def publish_deposition(self, deposition_id: int) -> dict[str, Any]:
        """
        Publish a deposition to mint the final DOI.

        Args:
            deposition_id: ID from create_deposition

        Returns:
            dict with "doi", "doi_url", and "record_url"

        Raises:
            PublishRejectedError: If Zenodo refused; nothing was minted by this request
            Exception: On any other failure; the DOI may have been minted all the same
        """
        logger.sync_info("Publishing Zenodo deposition", deposition_id=deposition_id)

        # Sent once: the answer to a repetition would say nothing about the first request
        response = await self._post(
            f"{self.base_url}/deposit/depositions/{deposition_id}/actions/publish",
            retry=False,
        )

        if response.status_code not in (200, 202):
            # Timeout, conflict and rate limit answers are not about the deposition
            rejected = 400 <= response.status_code < 500 and response.status_code not in (
                408,
                409,
                425,
                429,
            )
            raise (PublishRejectedError if rejected else ValueError)(
                f"Zenodo publish error {response.status_code}: {self._error_detail(response)}"
            )

        data = response.json()
        result = {
            "doi": data["doi"],
            "doi_url": data.get("doi_url", f"https://doi.org/{data['doi']}"),
            "record_url": data["links"]["html"],
        }

        logger.sync_info(
            "Zenodo deposition published",
            doi=result["doi"],
            record_url=result["record_url"],
        )

        return result

    async def _minted_after_all(
        self, deposition_id: int, certain: bool, error: Exception
    ) -> dict[str, Any]:
        """The DOI of a deposition after a failure, or else the right exception.

        Args:
            deposition_id: Deposition that could not be uploaded to or published
            certain: Whether a deposition that is unpublished now will stay so
            error: The failure
        """
        for delay in (0,) if certain else PUBLISH_CHECK_DELAYS:
            await asyncio.sleep(delay)
            try:
                current = await self.get_deposition(deposition_id)
            except Exception as e:
                logger.sync_warning(
                    "Could not check Zenodo deposition", deposition_id=deposition_id, error=str(e)
                )
                continue
            if current and current["submitted"]:
                return {key: current[key] for key in ("doi", "doi_url", "record_url")}
            if certain:
                raise error
        raise MintOutcomeUnknownError(str(error)) from error

    async def mint_doi_for_release(
        self,
        version: str,
        export_file_path: Path,
        gene_count: int,
        release_notes: str = "",
        deposition: dict[str, Any] | None = None,
        on_deposition: Callable[[int], None] | None = None,
    ) -> dict[str, Any]:
        """
        Full workflow: create deposition -> upload export -> publish -> return DOI.

        This is the main entry point called by ReleaseService.publish_release().

        Args:
            version: CalVer version (e.g., "2026.3")
            export_file_path: Path to the JSON export file
            gene_count: Number of genes in the release
            release_notes: Optional release notes
            deposition: Unpublished deposition that an earlier attempt created for the same
                file, as returned by get_deposition, to go on with
            on_deposition: Called with the deposition's ID before anything is published, to
                store it

        Returns:
            dict with "doi", "doi_url", "record_url"

        Raises:
            MintOutcomeUnknownError: If the DOI may or may not have been minted
            Exception: On any other failure; no DOI was minted
        """
        title = f"Kidney-Genetics Database - Version {version}"
        description = (
            f"<p>Kidney-Genetics Database release {version} containing "
            f"{gene_count:,} curated kidney disease-related genes with "
            f"comprehensive annotations from multiple sources.</p>"
        )
        if release_notes:
            description += f"<p>Release notes: {release_notes}</p>"

        creators = [
            {
                "name": "Popp, Bernt",
                "orcid": "0000-0002-3679-1081",
            }
        ]
        keywords = [
            "kidney genetics",
            "gene curation",
            "bioinformatics",
            "nephrology",
            "genomics",
        ]

        # Step 1: Create deposition
        reused, requested = deposition is not None, False
        if deposition is None:
            deposition = await self.create_deposition(
                title=title,
                description=description,
                version=version,
                creators=creators,
                keywords=keywords,
            )
            if on_deposition:
                on_deposition(deposition["id"])

        try:
            # Step 2: Upload export file
            await self.upload_file(
                bucket_url=deposition["bucket_url"],
                file_path=export_file_path,
            )
            # Step 3: Publish to mint DOI
            requested = True
            result = await self.publish_deposition(deposition_id=deposition["id"])
        except Exception as error:
            # An earlier attempt's request may still be under way, whatever this answer says
            certain = not reused and (not requested or isinstance(error, PublishRejectedError))
            result = await self._minted_after_all(deposition["id"], certain, error)

        await logger.info(
            "DOI minted for release",
            version=version,
            doi=result["doi"],
        )

        return result

    @staticmethod
    def generate_citation_text(
        version: str,
        gene_count: int,
        doi: str,
        published_at: str,
    ) -> str:
        """
        Generate formatted academic citation text.

        Args:
            version: CalVer version
            gene_count: Number of genes
            doi: Minted DOI string
            published_at: Publication date (ISO format or YYYY-MM-DD)

        Returns:
            Formatted citation string
        """
        year = published_at[:4]
        return (
            f"Kidney Genetics Database Consortium. ({year}). "
            f"Kidney Genetics Database - Version {version}. [Data set]. "
            f"{gene_count:,} curated genes. "
            f"https://doi.org/{doi}"
        )

    async def close(self) -> None:
        """Close the HTTP client."""
        await self._client.client.aclose()

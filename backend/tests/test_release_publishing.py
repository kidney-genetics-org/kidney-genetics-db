"""Publishing a release: one attempt at a time, one DOI, recoverable after failures."""

import asyncio
import json
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from app.core.config import settings
from app.core.exceptions import ResourceConflictError
from app.core.retry_utils import RetryConfig
from app.core.security import create_access_token
from app.main import app
from app.models.data_release import DataRelease
from app.models.user import User
from app.services import release_service as rs
from app.services import zenodo_service as zs
from app.services.release_service import ReleasePublishError, ReleaseService
from app.services.zenodo_service import MintOutcomeUnknownError, ZenodoService

VERSION = "2997.1"
DOI = "10.5281/zenodo.77"


class FakeZenodo:
    """Zenodo with one deposition; ``fail`` is raised after or instead of minting."""

    def __init__(self):
        self.created = 0
        self.minted: list[int] = []
        self.fail: Exception | None = None
        self.mint_before_failing = True
        self.reachable = True

    async def get_deposition(self, deposition_id):
        if not self.reachable:
            raise ValueError("Zenodo API error 503")
        submitted = deposition_id in self.minted
        return {
            "id": deposition_id,
            "submitted": submitted,
            "doi": DOI if submitted else None,
            "bucket_url": "bucket",
        }

    async def mint_doi_for_release(self, *, deposition=None, on_deposition=None, **_kwargs):
        if deposition is None:
            self.created += 1
        deposition_id = deposition["id"] if deposition else 76 + self.created
        if on_deposition:
            on_deposition(deposition_id)
        await asyncio.sleep(0.05)
        if self.fail is None or self.mint_before_failing:
            self.minted.append(deposition_id)
        if self.fail:
            raise self.fail
        return {"doi": DOI}

    async def close(self):
        pass


@pytest.fixture
def zenodo(monkeypatch):
    fake = FakeZenodo()
    monkeypatch.setattr(ReleaseService, "_get_zenodo_service", lambda self: fake)
    return fake


@pytest.fixture
def exports(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "EXPORT_DIR", str(tmp_path))
    rs._read_sidecar.cache_clear()
    rs._failed_snapshots.clear()
    return tmp_path


@pytest.fixture
def draft(db_session) -> DataRelease:
    release = DataRelease(version=VERSION, status="draft", release_notes="INTERNAL")
    db_session.add(release)
    db_session.commit()
    return release


@pytest.fixture
def admin_headers(admin_user):
    return {"Authorization": f"Bearer {create_access_token(admin_user.username, role='admin')}"}


def _add_gene(db, symbol: str) -> int:
    return db.execute(
        text(
            "INSERT INTO genes (hgnc_id, approved_symbol, aliases) VALUES (:h, :s, '{}')"
            " RETURNING id"
        ),
        {"h": f"HGNC:{symbol}", "s": symbol},
    ).scalar_one()


def _expire_lease(db, release) -> None:
    release.publish_started_at = datetime.now(timezone.utc) - rs.PUBLISH_LEASE
    db.commit()


# ---------------------------------------------------------------- claim


@pytest.mark.integration
async def test_simultaneous_publishes_mint_one_doi(test_engine, zenodo, exports, monkeypatch):
    """Two sessions with committed data, as two requests have."""
    payload = ({"version": VERSION, "gene_count": 0, "genes": []}, 0, 0, 0)
    monkeypatch.setattr(ReleaseService, "_fetch_export_payload", lambda *a: payload)
    with rs.SessionLocal() as setup:
        release = DataRelease(version=VERSION, status="draft")
        setup.add(release)
        setup.commit()
        release_id = release.id
    try:

        async def publish():
            with rs.SessionLocal() as db:
                return (await ReleaseService(db).publish_release(release_id, None)).doi

        results = await asyncio.gather(publish(), publish(), return_exceptions=True)

        assert zenodo.minted == [77]
        assert DOI in results
        assert sum(isinstance(r, ResourceConflictError) for r in results) == 1
    finally:
        with rs.SessionLocal() as db:
            db.query(DataRelease).filter_by(id=release_id).delete()
            db.commit()


@pytest.mark.integration
async def test_crashed_attempt_blocks_only_until_its_lease_ends(
    async_client, db_session, draft, exports, admin_headers, monkeypatch
):
    monkeypatch.setattr(settings, "ZENODO_API_TOKEN", None)
    draft.status = "publishing"
    draft.publish_started_at = datetime.now(timezone.utc) - timedelta(minutes=1)
    db_session.commit()
    url = f"/api/releases/{draft.id}"

    conflict = await async_client.post(f"{url}/publish", headers=admin_headers)
    assert conflict.status_code == 409
    assert "publish again after" in conflict.text
    edit = await async_client.patch(url, json={"version": "2997.2"}, headers=admin_headers)
    assert edit.status_code == 422
    assert (await async_client.delete(url, headers=admin_headers)).status_code == 422

    _expire_lease(db_session, draft)
    published = await async_client.post(f"{url}/publish", headers=admin_headers)
    assert published.status_code == 200
    assert published.json()["status"] == "published"


@pytest.mark.integration
async def test_failed_or_cancelled_attempt_returns_to_draft(
    db_session, draft, exports, zenodo, monkeypatch
):
    service = ReleaseService(db_session)
    with monkeypatch.context() as m:
        m.setattr(rs, "refresh_score_views", lambda _db: False)
        with pytest.raises(RuntimeError, match="stale scores"):
            await service.publish_release(draft.id, None)
    assert draft.status == "draft" and draft.publish_started_at is None

    task = asyncio.create_task(service.publish_release(draft.id, None))
    while not zenodo.created:
        await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert draft.status == "draft"

    # The next attempt goes on with the deposition and the file of the cancelled one, which
    # Zenodo may still publish
    checksum = draft.export_checksum
    _add_gene(db_session, "PUBLISH_LATER")
    released = await service.publish_release(draft.id, None)
    assert released.doi == DOI and zenodo.created == 1 and zenodo.minted == [77]
    assert released.export_checksum == checksum


@pytest.fixture
async def real_app(test_engine):
    """The app with its own sessions, and a committed published release and draft."""
    with rs.SessionLocal() as db:
        user = User(
            email="lock@example.org", username="locktest", hashed_password="x", role="admin"
        )
        releases = [
            DataRelease(version="2996.1", status="published"),
            DataRelease(version="2996.2", status="draft"),
        ]
        db.add_all([user, *releases])
        db.commit()
        ids = [r.id for r in releases]
        user_id = user.id
    headers = {"Authorization": f"Bearer {create_access_token('locktest', role='admin')}"}
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test", headers=headers
        ) as client:
            yield client, *ids
    finally:
        with rs.SessionLocal() as db:
            db.query(DataRelease).filter(DataRelease.id.in_(ids)).delete()
            db.query(User).filter_by(id=user_id).delete()
            db.commit()


@pytest.mark.integration
@pytest.mark.timeout(60)
async def test_concurrent_edits_do_not_block_the_event_loop(real_app):
    client, published, draft_id = real_app
    start = time.monotonic()

    url = f"/api/releases/{published}"
    patched, deleted, republished = await asyncio.gather(
        client.patch(url, json={"release_notes": "x"}),
        client.delete(url),
        client.post(f"{url}/publish"),
    )
    assert (patched.status_code, deleted.status_code) == (422, 422)
    # Publishing never waits, so it may meet the lock of one of the others
    assert republished.status_code in (409, 422)
    assert (await client.post(f"{url}/publish")).status_code == 422
    edits = await asyncio.gather(
        *(
            client.patch(f"/api/releases/{draft_id}", json={"release_notes": str(n)})
            for n in range(3)
        )
    )
    assert {r.status_code for r in edits} == {200}

    # A lock held elsewhere is a conflict, not a wait
    with rs.SessionLocal() as other:
        other.get(DataRelease, draft_id, with_for_update=True)
        for request in (
            client.patch(f"/api/releases/{draft_id}", json={"release_notes": "x"}),
            client.delete(f"/api/releases/{draft_id}"),
            client.post(f"/api/releases/{draft_id}/publish"),
        ):
            assert (await request).status_code == 409
    assert (await client.delete(f"/api/releases/{draft_id}")).status_code == 200
    assert time.monotonic() - start < 10  # a blocked loop waits 30 s for the idle timeout


# ---------------------------------------------------------------- one DOI


async def _lose_doi_after_minting(db, draft, monkeypatch) -> None:
    """Mint, then lose the database before the DOI is stored, and never return to draft."""
    real = ReleaseService._update_claimed

    def failing(self, release_id, claim, **values):
        if "zenodo_deposition_id" not in values:
            raise ConnectionError("database gone")
        return real(self, release_id, claim, **values)

    with monkeypatch.context() as m:
        m.setattr(ReleaseService, "_update_claimed", failing)
        with pytest.raises(ConnectionError):
            await ReleaseService(db).publish_release(draft.id, None)
    db.refresh(draft)
    assert draft.status == "publishing" and draft.doi is None
    _expire_lease(db, draft)


@pytest.mark.integration
async def test_retry_keeps_minted_doi_and_its_snapshot(
    db_session, draft, exports, zenodo, monkeypatch
):
    _add_gene(db_session, "PUBLISH_A")
    await _lose_doi_after_minting(db_session, draft, monkeypatch)
    checksum = draft.export_checksum
    _add_gene(db_session, "PUBLISH_B")  # must not get into the snapshot the DOI stands for

    released = await ReleaseService(db_session).publish_release(draft.id, None)

    assert zenodo.minted == [77]
    assert released.status == "published" and released.doi == DOI
    assert DOI in released.citation_text
    assert released.export_checksum == checksum
    path = Path(released.export_file_path)
    assert ReleaseService._calculate_checksum(path) == checksum
    export = json.loads(path.read_text())
    assert "PUBLISH_B" not in {g["approved_symbol"] for g in export["genes"]}
    assert export["release_date"] == released.published_at.isoformat()


@pytest.mark.integration
async def test_retry_refuses_when_minted_snapshot_is_gone(
    db_session, draft, exports, zenodo, monkeypatch
):
    await _lose_doi_after_minting(db_session, draft, monkeypatch)
    Path(draft.export_file_path).unlink()

    with pytest.raises(ReleasePublishError, match=DOI):
        await ReleaseService(db_session).publish_release(draft.id, None)
    assert draft.status == "draft" and zenodo.minted == [77]


@pytest.mark.integration
async def test_unknown_mint_outcome_stops_publishing_until_zenodo_answers(
    async_client, db_session, draft, exports, zenodo, admin_headers
):
    zenodo.fail = MintOutcomeUnknownError("timeout")
    url = f"/api/releases/{draft.id}/publish"
    unknown = await async_client.post(url, headers=admin_headers)
    assert unknown.status_code == 503
    assert "no second DOI" in unknown.text
    assert draft.status == "draft"

    zenodo.reachable = False
    assert (await async_client.post(url, headers=admin_headers)).status_code == 503

    zenodo.reachable = True
    published = await async_client.post(url, headers=admin_headers)
    assert published.json()["doi"] == DOI
    assert zenodo.minted == [77]


@pytest.mark.integration
async def test_draft_with_unclear_deposition_cannot_be_deleted(
    async_client, db_session, draft, exports, zenodo, admin_headers, monkeypatch
):
    zenodo.fail = MintOutcomeUnknownError("timeout")
    zenodo.mint_before_failing = False
    url = f"/api/releases/{draft.id}"
    assert (await async_client.post(f"{url}/publish", headers=admin_headers)).status_code == 503

    async def delete() -> httpx.Response:
        return await async_client.delete(url, headers=admin_headers)

    # Zenodo may still finish the request it did not answer
    recent = await delete()
    assert recent.status_code == 503 and "may still mint" in recent.text

    zenodo.reachable = False
    unreachable = await delete()
    assert unreachable.status_code == 503 and "Try again later" in unreachable.text
    zenodo.reachable = True
    with monkeypatch.context() as m:
        m.setattr(ReleaseService, "_get_zenodo_service", lambda self: None)
        unset = await delete()
    assert unset.status_code == 503 and "ZENODO_API_TOKEN" in unset.text

    monkeypatch.setattr(rs, "ZENODO_SETTLE_TIME", timedelta(0))
    zenodo.minted.append(77)
    minted = await delete()
    assert minted.status_code == 503 and DOI in minted.text and "Publish it again" in minted.text

    zenodo.minted.clear()
    assert (await delete()).status_code == 200


@pytest.mark.integration
async def test_delete_notices_a_publish_attempt_during_its_zenodo_check(real_app, zenodo, exports):
    """Another admin's attempt on the same deposition makes Zenodo's answer worthless."""
    _, _, release_id = real_app
    with rs.SessionLocal() as db:
        db.execute(
            text(
                "UPDATE data_releases SET zenodo_deposition_id = 77,"
                " updated_at = now() - interval '9 days' WHERE id = :id"
            ),
            {"id": release_id},
        )
        db.commit()

    real = zenodo.get_deposition

    async def answer_then_other_attempt(deposition_id):
        answer = await real(deposition_id)
        with rs.SessionLocal() as other:
            for status in ("publishing", "draft"):  # claimed, then outcome unknown
                other.get(DataRelease, release_id).status = status
                other.commit()
        return answer

    zenodo.get_deposition = answer_then_other_attempt
    with rs.SessionLocal() as db:
        with pytest.raises(ResourceConflictError):
            await ReleaseService(db).delete_release(release_id)
        assert db.get(DataRelease, release_id) is not None


@pytest.mark.integration
async def test_zenodo_failure_before_minting_does_not_block_publishing(
    db_session, draft, exports, zenodo
):
    zenodo.fail, zenodo.mint_before_failing = ValueError("upload failed"), False
    released = await ReleaseService(db_session).publish_release(draft.id, None)
    assert released.status == "published" and released.doi is None
    assert released.zenodo_deposition_id == 77


# ---------------------------------------------------------------- Zenodo client


@pytest.fixture
def api(tmp_path, monkeypatch):
    """ZenodoService on a fake HTTP API: ``responses`` maps "METHOD path-suffix" to a status."""

    class Api:
        def __init__(self):
            self.submitted = False
            self.publish_status = 202
            self.mints_on_get: int | None = None  # the check that first finds the DOI
            self.get_status = 200
            self.calls: list[str] = []

        def handle(self, request: httpx.Request) -> httpx.Response:
            path = request.url.path.removeprefix("/api/")
            if request.method == "GET" and self.mints_on_get is not None:
                self.mints_on_get -= 1
                self.submitted = self.mints_on_get <= 0
            self.calls.append(f"{request.method} {path}")
            record = {
                "id": 5,
                "submitted": self.submitted,
                "doi": DOI if self.submitted else "",
                "links": {"bucket": "https://sandbox.zenodo.org/api/files/b", "html": "h"},
                "metadata": {"prereserve_doi": {"doi": DOI}},
            }
            if path.endswith("/publish"):
                if self.mints_on_get is None and self.publish_status != 400:
                    self.submitted = True
                return httpx.Response(self.publish_status, json=record | {"doi": DOI})
            if request.method == "GET":
                return httpx.Response(self.get_status, json=record)
            if request.method == "POST":
                return httpx.Response(201, json=record)
            return httpx.Response(200, json=record)

    monkeypatch.setattr(zs, "PUBLISH_CHECK_DELAYS", (0, 0, 0))
    fake = Api()
    fake.service = ZenodoService(api_token="t")
    fake.service._client.client = httpx.AsyncClient(transport=httpx.MockTransport(fake.handle))
    fake.service._client.retry_config = RetryConfig(max_retries=0)
    fake.export = tmp_path / "x.json"
    fake.export.write_text("{}")
    return fake


def _mint(api, **kwargs):
    return api.service.mint_doi_for_release(
        version=VERSION, export_file_path=api.export, gene_count=1, **kwargs
    )


@pytest.mark.unit
async def test_mint_finds_doi_when_publish_answer_was_lost(api):
    api.publish_status = 504
    stored = []
    assert (await _mint(api, on_deposition=stored.append))["doi"] == DOI
    assert stored == [5]


@pytest.mark.unit
async def test_mint_reports_unknown_outcome(api):
    api.publish_status, api.get_status = 504, 503
    with pytest.raises(MintOutcomeUnknownError):
        await _mint(api)
    assert sum(call.endswith("/publish") for call in api.calls) == 1


@pytest.mark.unit
async def test_mint_waits_for_slow_zenodo_before_giving_up(api):
    api.publish_status, api.mints_on_get = 504, 3
    assert (await _mint(api))["doi"] == DOI

    # Not minted yet is not the same as not minted
    api.mints_on_get = 100
    with pytest.raises(MintOutcomeUnknownError):
        await _mint(api)


@pytest.mark.unit
async def test_refusal_is_final_only_for_a_new_deposition(api):
    api.publish_status = 400
    with pytest.raises(zs.PublishRejectedError):
        await _mint(api)
    # An earlier attempt's request for this deposition may still be under way
    with pytest.raises(MintOutcomeUnknownError):
        await _mint(api, deposition=await api.service.get_deposition(5))


@pytest.mark.unit
async def test_mint_uses_earlier_deposition_again(api):
    deposition = await api.service.get_deposition(5)
    assert deposition["submitted"] is False and deposition["doi"] is None
    assert (await _mint(api, deposition=deposition))["doi"] == DOI
    assert "POST deposit/depositions" not in api.calls
    assert "PUT files/b/x.json" in api.calls

    api.get_status = 404
    assert await api.service.get_deposition(5) is None


# ---------------------------------------------------------------- visibility


@pytest.mark.integration
async def test_only_admins_see_unpublished_releases(
    async_client, db_session, draft, admin_headers, test_user, exports
):
    db_session.add(
        DataRelease(
            version="2997.3",
            status="published",
            export_file_path=str(exports / "kidney-genetics-db_2997.3.json"),
        )
    )
    db_session.commit()
    user_headers = {"Authorization": f"Bearer {create_access_token(test_user.username)}"}

    async def listed(headers=None, query=""):
        response = await async_client.get(f"/api/releases/{query}", headers=headers)
        assert response.status_code == 200
        assert str(exports) not in response.text
        return {r["version"] for r in response.json()["data"]}, response.json()["meta"]["total"]

    for headers in (None, user_headers):
        versions, total = await listed(headers)
        assert "2997.3" in versions and VERSION not in versions
        assert total == len(versions)
        assert (await listed(headers, "?status=draft")) == (set(), 0)
        for path in ("", "/genes", "/export"):
            hidden = await async_client.get(f"/api/releases/{VERSION}{path}", headers=headers)
            assert hidden.status_code == 404
    versions, _ = await listed(admin_headers)
    assert {VERSION, "2997.3"} <= versions
    detail = await async_client.get(f"/api/releases/{VERSION}", headers=admin_headers)
    assert detail.json()["release_notes"] == "INTERNAL"

    # An expired session must be refreshed, not quietly shown the public list
    expired = create_access_token("admin", expires_delta=timedelta(minutes=-1), role="admin")
    response = await async_client.get(
        "/api/releases/", headers={"Authorization": f"Bearer {expired}"}
    )
    assert response.status_code == 401


# ---------------------------------------------------------------- export files


@pytest.mark.integration
async def test_export_dir_setting_and_older_paths(
    async_client, db_session, draft, exports, tmp_path_factory, monkeypatch
):
    monkeypatch.setattr(settings, "ZENODO_API_TOKEN", None)
    released = await ReleaseService(db_session).publish_release(draft.id, None)
    name = f"kidney-genetics-db_{VERSION}.json"
    assert Path(released.export_file_path) == exports / name
    content = (exports / name).read_bytes()

    async def download() -> httpx.Response:
        return await async_client.get(f"/api/releases/{VERSION}/export")

    assert (await download()).content == content

    # A path relative to the working directory, as stored before EXPORT_DIR existed
    cwd = tmp_path_factory.mktemp("cwd")
    (cwd / "exports").mkdir()
    for file in (exports / name, rs._sidecar_path(exports / name)):
        file.rename(cwd / "exports" / file.name)
    monkeypatch.chdir(cwd)
    released.export_file_path = f"exports/{name}"
    db_session.commit()
    assert (await download()).content == content

    # The same row after its files were moved to EXPORT_DIR
    for file in list((cwd / "exports").iterdir()):
        file.rename(exports / file.name)
    assert (await download()).content == content
    genes = await async_client.get(f"/api/releases/{VERSION}/genes")
    assert genes.json()["data"]["total"] == released.gene_count

    # Nothing but the release's own export file is ever served
    secret = exports / "secret.json"
    secret.write_text("[]")
    for path in (str(secret), "exports/../../etc/passwd", "/etc/passwd"):
        released.export_file_path = path
        db_session.commit()
        assert (await download()).status_code == 404


@pytest.mark.integration
def test_export_is_reproducible_and_keeps_infinity(db_session, exports):
    gene_id = _add_gene(db_session, "PUBLISH_ORDER")
    for source in ("HPO", "ClinGen", "GenCC"):
        db_session.execute(
            text(
                "INSERT INTO gene_evidence (gene_id, source_name, evidence_data)"
                " VALUES (:g, :s, '{}')"
            ),
            {"g": gene_id, "s": source},
        )
        db_session.execute(
            text(
                "INSERT INTO gene_annotations (gene_id, source, annotations) VALUES (:g, :s, '{}')"
            ),
            {"g": gene_id, "s": source.lower()},
        )
    service = ReleaseService(db_session)
    now = datetime.now(timezone.utc)

    path, *_ = service._export_release_sync(VERSION, now)
    first = path.read_bytes()
    gene = next(g for g in json.loads(first)["genes"] if g["approved_symbol"] == "PUBLISH_ORDER")
    assert gene["temporal"]["valid_to"] == "infinity"
    assert [e["source_name"] for e in gene["evidence"]] == ["ClinGen", "GenCC", "HPO"]
    assert [a["source"] for a in gene["annotations"]] == ["clingen", "gencc", "hpo"]

    # Rewriting rows moves them in the table without changing the data
    db_session.execute(text("UPDATE gene_evidence SET source_name = source_name"))
    db_session.execute(text("UPDATE gene_annotations SET source = source WHERE source = 'clingen'"))
    path, *_ = service._export_release_sync(VERSION, now)
    assert path.read_bytes() == first


@pytest.mark.integration
async def test_publishing_stops_when_the_deposition_cannot_be_stored(
    db_session, draft, exports, zenodo, monkeypatch
):
    """Published without a DOI is final, so our own failure must not end there."""
    service = ReleaseService(db_session)
    real = service._update_claimed

    def update(release_id, claim, **values):
        if "zenodo_deposition_id" in values:
            raise OperationalError("UPDATE", {}, Exception("connection lost"))
        return real(release_id, claim, **values)

    monkeypatch.setattr(service, "_update_claimed", update)
    with pytest.raises(rs.ReleasePublishError, match="no DOI was minted"):
        await service.publish_release(draft.id, None)
    db_session.refresh(draft)
    assert draft.status == "draft"
    assert zenodo.minted == []


@pytest.mark.unit
def test_an_abandoned_export_leaves_the_files_alone(tmp_path):
    path = tmp_path / "release.json"
    path.write_text("published")
    abandoned = threading.Event()
    abandoned.set()
    with pytest.raises(RuntimeError, match="cancelled publish attempt"):
        rs._write_json(path, {"a": 1}, abandoned)
    assert [p.name for p in tmp_path.iterdir()] == [path.name]
    assert path.read_text() == "published"
    rs._write_json(path, {"a": 1})
    assert json.loads(path.read_text()) == {"a": 1}
    assert path.stat().st_mode & 0o777 == 0o644  # other users copy the exports

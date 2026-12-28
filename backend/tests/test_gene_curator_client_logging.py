"""A failed Gene Curator call is logged (the warning used to be an un-awaited coroutine)."""

from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from app.core.config import settings
from app.core.logging.unified_logger import UnifiedLogger
from app.services import gene_curator_client


@pytest.mark.unit
@pytest.mark.filterwarnings("error::RuntimeWarning")
def test_failed_provisioning_is_logged(monkeypatch: pytest.MonkeyPatch) -> None:
    messages: list[str] = []

    def sync_log(self: UnifiedLogger, level: str, message: str, **kwargs: Any) -> None:
        messages.append(message)

    monkeypatch.setattr(UnifiedLogger, "sync_log", sync_log)
    monkeypatch.setattr(settings, "GENE_CURATOR_BASE_URL", "http://gc.local")
    monkeypatch.setattr(settings, "GENE_CURATOR_SCOPE_ID", "scope")
    monkeypatch.setattr(settings, "GENE_CURATOR_SERVICE_TOKEN", SecretStr("t"))
    real_client = httpx.Client
    transport = httpx.MockTransport(lambda _request: httpx.Response(500, json={"detail": "down"}))
    monkeypatch.setattr(
        gene_curator_client.httpx, "Client", lambda **_: real_client(transport=transport)
    )

    result = gene_curator_client.provision_scope_member(
        email="a@example.org", full_name=None, orcid=None, affiliation=None
    )
    assert result.status == "error"
    assert messages == ["Gene Curator member provisioning returned error"]

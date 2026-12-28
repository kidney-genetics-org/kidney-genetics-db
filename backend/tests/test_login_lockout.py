"""Account lockout counts parallel guesses, restarts after a lock, and follows the admin setting."""

import asyncio
from collections.abc import AsyncGenerator, Iterator
from datetime import datetime, timedelta, timezone

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import SessionLocal, get_db
from app.core.security import create_access_token
from app.main import app
from app.models.system_setting import SettingAuditLog, SystemSetting
from app.models.user import User
from app.services.settings_service import runtime_int
from tests.fixtures.auth import get_or_create_user

PASSWORD = "Synthetic-Lock-Pw-2Hd!"
NAME = "lockout_user"


async def _login(client: AsyncClient, password: str = "wrong") -> int:
    resp = await client.post("/api/auth/login", data={"username": NAME, "password": password})
    return resp.status_code


@pytest.fixture
def committed_user(test_engine) -> Iterator[int]:
    """A committed row: parallel requests need their own connections to race."""
    with SessionLocal() as db:
        user = get_or_create_user(db, NAME, f"{NAME}@example.com", PASSWORD, "viewer")
        user_id = user.id
    yield user_id
    with SessionLocal() as db:
        db.query(User).filter(User.id == user_id).delete()
        db.commit()


@pytest.fixture
async def racing_client() -> AsyncGenerator[AsyncClient, None]:
    def own_session() -> Iterator[Session]:
        with SessionLocal() as db:
            yield db

    app.dependency_overrides[get_db] = own_session
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client
    app.dependency_overrides.clear()


def _state(user_id: int) -> tuple[int, datetime | None]:
    with SessionLocal() as db:
        user = db.get(User, user_id)
        assert user is not None
        return user.failed_login_attempts, user.locked_until


@pytest.mark.integration
async def test_parallel_wrong_passwords_are_all_counted(
    racing_client: AsyncClient, committed_user: int
) -> None:
    wrong = settings.MAX_LOGIN_ATTEMPTS - 1
    assert await asyncio.gather(*(_login(racing_client) for _ in range(wrong))) == [401] * wrong
    assert _state(committed_user) == (wrong, None)

    await asyncio.gather(*(_login(racing_client) for _ in range(6)))
    attempts, locked_until = _state(committed_user)
    assert locked_until is not None
    assert attempts == settings.MAX_LOGIN_ATTEMPTS  # guesses during the lock do not count
    assert await _login(racing_client, PASSWORD) == 401


@pytest.mark.integration
async def test_a_lock_set_during_the_password_check_still_holds(
    racing_client: AsyncClient, committed_user: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.api.endpoints import auth

    def lock_meanwhile(_password: str, _hash: str) -> bool:
        with SessionLocal() as db:
            until = datetime.now(timezone.utc) + timedelta(minutes=5)
            db.query(User).filter(User.id == committed_user).update({"locked_until": until})
            db.commit()
        return True

    monkeypatch.setattr(auth, "verify_password", lock_meanwhile)
    assert await _login(racing_client, PASSWORD) == 401
    assert _state(committed_user)[1] is not None


@pytest.mark.integration
async def test_a_password_changed_during_the_password_check_ends_the_sign_in(
    racing_client: AsyncClient, committed_user: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.api.endpoints import auth

    def reset_meanwhile(_password: str, _hash: str) -> bool:
        with SessionLocal() as db:
            changed = {"hashed_password": "changed", "refresh_token": None}
            db.query(User).filter(User.id == committed_user).update(changed)
            db.commit()
        return True

    monkeypatch.setattr(auth, "verify_password", reset_meanwhile)
    assert await _login(racing_client, PASSWORD) == 401
    with SessionLocal() as db:
        assert db.get(User, committed_user).refresh_token is None


@pytest.mark.integration
async def test_one_typo_after_an_expired_lock_does_not_lock_again(
    async_client: AsyncClient, db_session: Session
) -> None:
    user = get_or_create_user(db_session, NAME, f"{NAME}@example.com", PASSWORD, "viewer")
    user.failed_login_attempts = settings.MAX_LOGIN_ATTEMPTS
    user.locked_until = datetime.now(timezone.utc) - timedelta(seconds=1)
    db_session.commit()
    assert await _login(async_client) == 401
    db_session.refresh(user)
    assert (user.failed_login_attempts, user.locked_until) == (1, None)
    assert await _login(async_client, PASSWORD) == 200


@pytest.mark.integration
async def test_admin_settings_control_lockout_and_token_lifetime(
    async_client: AsyncClient, db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.api.endpoints.admin_settings import get_settings_service
    from app.services.settings_service import SettingsService

    class InlineService(SettingsService):
        """The test session cannot be used from the service's thread pool."""

        async def update_setting(self, *args, **kwargs):
            return self._update_setting_sync(
                kwargs["setting_id"], kwargs["new_value"], kwargs["user_id"], None, None, None
            )

    app.dependency_overrides[get_settings_service] = lambda: InlineService(db_session)
    admin = get_or_create_user(db_session, "lock_adm", "lock_adm@example.com", PASSWORD, "admin")
    user = get_or_create_user(db_session, NAME, f"{NAME}@example.com", PASSWORD, "viewer")
    bearer = {"Authorization": f"Bearer {create_access_token(subject=admin.username)}"}
    ids = dict(db_session.query(SystemSetting.key, SystemSetting.id).all())

    async def put(key: str, value: int) -> int:
        resp = await async_client.put(
            f"/api/admin/settings/{ids[key]}", json={"value": value}, headers=bearer
        )
        return resp.status_code

    # Until an admin saves a value the environment decides, not the seeded row
    monkeypatch.setattr(settings, "MAX_LOGIN_ATTEMPTS", 9)
    assert runtime_int(db_session, "security.max_login_attempts") == 9

    assert await put("security.max_login_attempts", 0) == 400
    assert await put("security.max_login_attempts", 2) == 200
    assert await put("security.account_lockout_minutes", 60) == 200
    assert await put("security.jwt_expire_minutes", 7) == 200
    assert await put("cache.default_ttl", 7) == 400
    assert db_session.query(SettingAuditLog).filter_by(changed_by_id=admin.id).count() == 3

    resp = await async_client.post("/api/auth/login", data={"username": NAME, "password": PASSWORD})
    assert resp.json()["expires_in"] == 7 * 60
    for _ in range(2):
        assert await _login(async_client) == 401
    db_session.refresh(user)
    assert user.locked_until > datetime.now(timezone.utc) + timedelta(minutes=50)

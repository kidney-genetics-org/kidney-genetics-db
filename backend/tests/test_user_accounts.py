"""Email addresses ignore case, and users other records refer to cannot be deleted."""

from unittest.mock import AsyncMock

import pytest
from httpx import AsyncClient
from sqlalchemy import event, text
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.security import create_access_token
from app.models.backup_job import BackupJob
from app.models.user import User
from tests.fixtures.auth import get_or_create_user

PASSWORD = "Synthetic-Mail-Pw-6Vb!"


@pytest.fixture
def admin(db_session: Session) -> User:
    return get_or_create_user(db_session, "mail_adm", "mail_adm@example.org", PASSWORD, "admin")


@pytest.fixture
def legacy(db_session: Session) -> User:
    """An account stored before addresses were lower-cased."""
    user = get_or_create_user(db_session, "mail_old", "x@example.org", PASSWORD, "viewer")
    db_session.execute(
        text("UPDATE users SET email = 'Boss.Old@Example.org' WHERE id = :i"), {"i": user.id}
    )
    db_session.commit()
    db_session.refresh(user)
    assert user.email == "Boss.Old@Example.org"
    return user


def _bearer(user: User) -> dict[str, str]:
    return {"Authorization": f"Bearer {create_access_token(subject=user.username)}"}


def _registration(email: str, username: str) -> dict[str, str]:
    return {"email": email, "username": username, "password": PASSWORD}


@pytest.mark.integration
async def test_an_address_in_other_case_is_the_same_account(
    async_client: AsyncClient, db_session: Session, admin: User, legacy: User
) -> None:
    dup = await async_client.post(
        "/api/auth/register",
        json=_registration("boss.old@example.org", "mail_dup"),
        headers=_bearer(admin),
    )
    assert dup.status_code == 400
    assert "already registered" in dup.text

    new = await async_client.post(
        "/api/auth/register",
        json=_registration("New.Person@Example.org", "mail_new"),
        headers=_bearer(admin),
    )
    assert new.status_code == 200, new.text
    assert new.json()["email"] == "new.person@example.org"

    taken = await async_client.put(
        f"/api/auth/users/{new.json()['id']}",
        json={"email": "BOSS.old@example.org"},
        headers=_bearer(admin),
    )
    assert taken.status_code == 400

    for typed in ("boss.old@example.org", "BOSS.OLD@EXAMPLE.ORG", "Boss.Old@Example.org"):
        resp = await async_client.post(
            "/api/auth/login", data={"username": typed, "password": PASSWORD}
        )
        assert resp.status_code == 200, typed


@pytest.mark.integration
async def test_existing_case_variants_can_still_both_sign_in(
    async_client: AsyncClient, db_session: Session, legacy: User
) -> None:
    get_or_create_user(db_session, "mail_twin", "boss.old@example.org", "Other-Pw-1!", "viewer")
    for typed, password in (
        ("Boss.Old@Example.org", PASSWORD),
        ("boss.old@example.org", "Other-Pw-1!"),
    ):
        resp = await async_client.post(
            "/api/auth/login", data={"username": typed, "password": password}
        )
        assert resp.status_code == 200, resp.text


@pytest.mark.integration
async def test_password_reset_ignores_case(
    async_client: AsyncClient, db_session: Session, legacy: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "SMTP_HOST", "smtp.example.org")
    sender = AsyncMock()
    monkeypatch.setattr("app.api.endpoints.auth.send_email", sender)
    resp = await async_client.post(
        "/api/auth/forgot-password", json={"email": "boss.old@example.org"}
    )
    assert resp.status_code == 200
    assert sender.await_count == 1


@pytest.mark.integration
async def test_deleting_a_user_with_backups_is_a_conflict(
    async_client: AsyncClient, db_session: Session, admin: User
) -> None:
    owner = get_or_create_user(db_session, "del_owner", "del_owner@example.org", PASSWORD, "admin")
    free = get_or_create_user(db_session, "del_free", "del_free@example.org", PASSWORD, "viewer")
    owner_id, free_id = owner.id, free.id
    db_session.add(BackupJob(filename="b.dump", file_path="/tmp/b.dump", created_by_id=owner_id))
    db_session.commit()

    resp = await async_client.delete(f"/api/auth/users/{owner_id}", headers=_bearer(admin))
    assert resp.status_code == 409, resp.text
    assert "deactivate" in resp.text
    assert db_session.get(User, owner_id) is not None

    resp = await async_client.delete(f"/api/auth/users/{free_id}", headers=_bearer(admin))
    assert resp.status_code == 200, resp.text


@pytest.mark.integration
async def test_deleting_a_user_does_not_load_their_log_rows(db_session: Session) -> None:
    user = get_or_create_user(db_session, "del_logs", "del_logs@example.org", PASSWORD, "viewer")
    log_id = db_session.execute(
        text(
            "INSERT INTO system_logs (timestamp, level, message, logger, user_id)"
            " VALUES (now(), 'INFO', 'm', 'l', :u) RETURNING id"
        ),
        {"u": user.id},
    ).scalar_one()
    db_session.commit()
    db_session.refresh(user)

    statements: list[str] = []

    def record(_conn, _cursor, statement, *_args) -> None:
        statements.append(statement)

    bind = db_session.get_bind()
    event.listen(bind, "before_cursor_execute", record)
    try:
        db_session.delete(user)
        db_session.commit()
    finally:
        event.remove(bind, "before_cursor_execute", record)
    assert not [s for s in statements if "system_logs" in s]
    left = text("SELECT user_id FROM system_logs WHERE id = :i")
    assert db_session.execute(left, {"i": log_id}).scalar_one() is None


@pytest.mark.integration
@pytest.mark.parametrize(
    ("role", "expected"), [("reviewer", 200), ("curator", 200), ("admin", 200), ("viewer", 403)]
)
async def test_every_assignable_role_can_open_the_review_queue(
    async_client: AsyncClient, db_session: Session, role: str, expected: int
) -> None:
    user = get_or_create_user(db_session, "queue_user", "queue_user@example.org", PASSWORD, role)
    resp = await async_client.get("/api/reviews/my-queue", headers=_bearer(user))
    assert resp.status_code == expected, resp.text

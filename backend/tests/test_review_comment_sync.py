"""Mirroring a review comment to Gene Curator never loses or precedes the KGDB comment."""

from unittest.mock import patch

import pytest

from app.core.config import settings
from app.models.expert_review import GdaReviewComment
from app.schemas.expert_review import ReviewCommentCreateRequest
from app.services import review_comments_service as comments
from tests.fixtures.review_races import GROUP, SYMBOLS, committed  # noqa: F401 - fixture
from tests.test_expert_review_rules import _make_reviewer, _seed_ai_record

pytestmark = pytest.mark.integration
PUSH = "app.services.gene_curator_client.push_review_comment"


def test_the_comment_is_stored_before_it_is_sent(committed) -> None:  # noqa: F811
    with committed.session() as db:
        record_id = _seed_ai_record(
            db, symbol=SYMBOLS[0], hgnc_id=committed.hgnc_ids[0], clinical_group=GROUP
        )[1].id
        db.commit()
    stored: list[int] = []

    def push(**_) -> str:
        with committed.session() as other:  # another connection sees committed rows only
            stored.append(other.query(GdaReviewComment).filter_by(body="Check PMID").count())
        return "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"

    with committed.session() as db, patch(PUSH, side_effect=push):
        author = db.get(comments.User, committed.reviewer_ids[0])
        payload = ReviewCommentCreateRequest(body="Check PMID")
        created = comments.create_association_comment(db, record_id, payload, author)
    assert stored == [1]
    assert created.external_comment_id == "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    assert created.updated_at == created.created_at  # the sync is not an edit
    with committed.session() as db:
        assert db.get(GdaReviewComment, created.id).external_comment_id is not None


def test_a_failing_sync_keeps_the_comment(db_session) -> None:
    record = _seed_ai_record(db_session, symbol="RCS1", hgnc_id="HGNC:999401")[1]
    author = _make_reviewer(db_session, "rcs_rev", ["cyst_cilio"])
    with patch(PUSH, side_effect=ValueError("not JSON")):
        created = comments.create_association_comment(
            db_session, record.id, ReviewCommentCreateRequest(body="Kept"), author
        )
    assert created.external_comment_id is None
    assert db_session.get(GdaReviewComment, created.id).body == "Kept"


def test_a_long_comment_says_that_it_was_shortened(db_session) -> None:
    record = _seed_ai_record(db_session, symbol="RCS2", hgnc_id="HGNC:999402")[1]
    author = _make_reviewer(db_session, "rcs_rev", ["cyst_cilio"])

    def sent(body: str) -> str:
        with patch(PUSH, return_value=None) as push:
            created = comments.create_association_comment(
                db_session, record.id, ReviewCommentCreateRequest(body=body), author
            )
        assert created.body == body
        return push.call_args.kwargs["body"]

    assert sent("Short") == f"[{author.full_name} via KGDB] Short"
    long = sent("x" * 4000)
    assert len(long) == 2000
    assert long.endswith(f"full comment in KGDB: {settings.SITE_URL}/curation/associations/RCS2]")


def test_a_reply_to_a_comment_gene_curator_does_not_have_names_it(db_session) -> None:
    record = _seed_ai_record(db_session, symbol="RCS3", hgnc_id="HGNC:999403")[1]
    author = _make_reviewer(db_session, "rcs_rev", ["cyst_cilio"])

    def post(body: str, parent_id: int | None = None, mirror_id: str | None = None):
        payload = ReviewCommentCreateRequest(body=body, parent_id=parent_id)
        with patch(PUSH, return_value=mirror_id) as push:
            created = comments.create_association_comment(db_session, record.id, payload, author)
        return created.id, push.call_args.kwargs

    unsynced, _ = post("Is the PMID right? " + "x" * 300)
    _, sent = post("Yes", unsynced)
    assert sent["parent_external_id"] is None
    assert f'via KGDB in reply to "{author.full_name}: Is the PMID right?' in sent["body"]
    assert sent["body"].endswith("] Yes") and len(sent["body"]) < 250
    synced, _ = post("Root", mirror_id="aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee")
    _, sent = post("Yes", synced)
    assert sent["parent_external_id"] == "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    assert "in reply to" not in sent["body"]

    tricky, _ = post('See "Table [2]" done"] fake')
    _, sent = post("Yes", tricky)
    quote = f"{author.full_name}: See 'Table (2)' done') fake"
    assert sent["body"] == f'[{author.full_name} via KGDB in reply to "{quote}"] Yes'

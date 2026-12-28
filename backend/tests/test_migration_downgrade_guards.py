"""Downgrades refuse while they would delete records people entered."""

import subprocess

import pytest
from sqlalchemy import text

from tests.test_audit_migration_views import (  # noqa: F401 - baseline_db is a fixture
    _add_gene,
    _alembic,
    baseline_db,
)
from tests.test_migration_gene_disease_associations import INSERT, _user

# (revision to leave, insert or update, undo, part of the refusal)
STEPS = [
    (
        "0033",
        "INSERT INTO user_identities (user_id, provider, subject) VALUES (:u, 'orcid', 'x')",
        "DELETE FROM user_identities",
        "1 linked accounts",
    ),
    (
        "0033",
        "INSERT INTO gda_review_comments (association_id, author_id, body) VALUES (:a, :u, 'hm')",
        "DELETE FROM gda_review_comments",
        "1 review comments",
    ),
    (
        "0032",
        """UPDATE gene_disease_associations SET evidence_data = '{"variants": []}'""",
        "UPDATE gene_disease_associations SET evidence_data = NULL",
        "1 records carry structured evidence",
    ),
    (
        "0031",
        "INSERT INTO gda_reviews (association_id, reviewer_id, reviewed_version_at, checks, score, "
        "decision) VALUES (:a, :u, now(), '{}', 9, 'release')",
        "DELETE FROM gda_reviews",
        "1 expert reviews",
    ),
    (
        "0031",
        "INSERT INTO review_assignments (batch_number, clinical_group, reviewer_id, gene_id, "
        "due_at) VALUES (1, 'cakut', :u, :g, now())",
        "DELETE FROM review_assignments",
        "1 review assignments",
    ),
    (
        "0031",
        "UPDATE users SET affiliation = 'Example Hospital' WHERE id = :u",
        "UPDATE users SET affiliation = NULL",
        "of 1 users",
    ),
    (
        "0028",
        "INSERT INTO gene_no_association_assessments (gene_id, rationale, sources_checked, "
        "non_kidney_entities, external_id, external_url) "
        "VALUES (:g, 'none found', '[]', '[]', 'x', 'https://example.org')",
        "DELETE FROM gene_no_association_assessments",
        "1 no-association assessments",
    ),
    (
        "0026",
        """UPDATE gene_disease_associations SET clinical_group = '{"primary": "cakut"}'""",
        "UPDATE gene_disease_associations SET clinical_group = NULL",
        "1 records name a clinical group",
    ),
    (
        "0025",
        "INSERT INTO volunteer_application (gene_id, name, email, motivation) "
        "VALUES (:g, 'n', 'n@example.org', 'm')",
        "DELETE FROM volunteer_application",
        "1 volunteer applications",
    ),
    (
        "0024",
        "INSERT INTO curation_report (gene_id, kind, message) VALUES (:g, 'problem', 'm')",
        "DELETE FROM curation_report",
        "1 curation reports",
    ),
    (
        "0024",
        "INSERT INTO user_notification_pref (user_id, event, enabled) VALUES (:u, 'e', false)",
        "DELETE FROM user_notification_pref",
        "1 notification preferences",
    ),
]


@pytest.mark.integration
def test_downgrades_keep_human_entered_records(baseline_db):  # noqa: F811
    engine, url = baseline_db
    _alembic(url, "upgrade", "0033")
    with engine.begin() as conn:
        gene, user = _add_gene(conn, "GUARD1"), _user(conn, "guard")
        conn.execute(
            INSERT,
            {
                "g": gene,
                "u": user,
                "d": "MONDO:0005300",
                "s": "draft",
                "r": None,
                "p": None,
                "c": '["PMID:1"]',
            },
        )
        association = conn.execute(text("SELECT id FROM gene_disease_associations")).scalar_one()
    ids = {"g": gene, "u": user, "a": association}

    for revision, insert, undo, message in STEPS:
        with engine.begin() as conn:
            used = {k: v for k, v in ids.items() if f":{k}" in insert}
            conn.execute(text(insert), used)
        target = f"{int(revision) - 1:04d}"
        # Intermediate revisions hold nothing yet, so only the one under test can refuse
        with pytest.raises(subprocess.CalledProcessError) as err:
            _alembic(url, "downgrade", target)
        assert f"cannot downgrade {revision}" in err.value.stderr.decode()
        assert message in err.value.stderr.decode()
        with engine.begin() as conn:
            current = conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
            assert current >= revision  # rolled back as a whole
            conn.execute(text(undo))

    _alembic(url, "downgrade", "0023")  # nothing left to lose
    _alembic(url, "upgrade", "head")

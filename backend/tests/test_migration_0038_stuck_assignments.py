"""Migration 0038: assignments whose records left the review are closed, live ones are kept."""

import pytest
from sqlalchemy import text

from tests.test_audit_migration_views import (  # noqa: F401 - baseline_db is a fixture
    _alembic,
    baseline_db,
)


@pytest.mark.integration
def test_0038_closes_only_stuck_assignments(baseline_db):  # noqa: F811
    engine, url = baseline_db
    _alembic(url, "upgrade", "0037")
    with engine.begin() as conn:
        user = conn.execute(
            text(
                "INSERT INTO users (email, username, hashed_password, role, is_active, is_verified, is_admin, failed_login_attempts) VALUES "
                "('r38@example.org', 'r38', 'x', 'reviewer', true, true, false, 0) RETURNING id"
            )
        ).scalar_one()
        curator = conn.execute(
            text(
                "INSERT INTO users (email, username, hashed_password, role, is_active, is_verified, is_admin, failed_login_attempts) VALUES "
                "('c38@example.org', 'c38', 'x', 'curator', true, true, false, 0) RETURNING id"
            )
        ).scalar_one()

        def gene(n: int, records: list[dict], assigned: bool = True, reviewed: bool = False):
            gid = conn.execute(
                text("INSERT INTO genes (approved_symbol, hgnc_id) VALUES (:s, :h) RETURNING id"),
                {"s": f"M38{n}", "h": f"HGNC:99938{n}"},
            ).scalar_one()
            ids = []
            for i, rec in enumerate(records):
                values = {"status": "published", "state": "in_review", "signed": False} | rec
                ids.append(
                    conn.execute(
                        text(
                            "INSERT INTO gene_disease_associations (gene_id, disease_id, "
                            "disease_name, evidence_strength, source, external_id, external_url, "
                            "citations, status, curator_id, published_at, approval_kind, "
                            "review_state, human_reviewed_at, human_reviewer_id) VALUES (:g, :d, "
                            "'d', 'Definitive', 'gene_curator', :x, 'https://x', '[\"PMID:1\"]', "
                            ":status, :c, now(), 'ai', :state, CASE WHEN :signed THEN now() END, "
                            "CASE WHEN :signed THEN :c END) RETURNING id"
                        ),
                        {
                            "g": gid,
                            "d": f"MONDO:000000{i}",
                            "x": f"{n}-{i}",
                            "c": curator,
                            **values,
                        },
                    ).scalar_one()
                )
            if assigned:
                aid = conn.execute(
                    text(
                        "INSERT INTO review_assignments (batch_number, clinical_group, "
                        "reviewer_id, gene_id, due_at) VALUES (1, 'cakut', :u, :g, now()) "
                        "RETURNING id"
                    ),
                    {"u": user, "g": gid},
                ).scalar_one()
                if reviewed:
                    conn.execute(
                        text(
                            "INSERT INTO gda_reviews (association_id, assignment_id, reviewer_id, "
                            "reviewed_version_at, checks, score, decision) VALUES (:r, :a, :u, "
                            "now(), '{}', 9, 'release')"
                        ),
                        {"r": ids[0], "a": aid, "u": user},
                    )
            return gid

        signed = {"state": None, "signed": True}
        live = gene(1, [signed, {}])
        confirmed = gene(2, [signed])
        reimported = gene(3, [{"state": None}])
        returned = gene(4, [{"status": "draft"}])
        half = gene(5, [signed, {"state": None}], reviewed=True)
        discussed = gene(6, [{"state": "under_discussion"}], assigned=False)
        orphan = gene(7, [{}], assigned=False)

    def user_nullable() -> bool:
        with engine.connect() as conn:
            return (
                conn.execute(
                    text(
                        "SELECT is_nullable FROM information_schema.columns WHERE table_name = "
                        "'gene_disease_association_events' AND column_name = 'user_id'"
                    )
                ).scalar_one()
                == "YES"
            )

    def rows(sql: str) -> dict:
        with engine.connect() as conn:
            return {r[0]: r[1] for r in conn.execute(text(sql))}

    assignments = "SELECT gene_id, state FROM review_assignments"
    labels = "SELECT gene_id, max(review_state) FROM gene_disease_associations GROUP BY gene_id"
    human = (
        "SELECT id, concat(human_reviewed_at, human_reviewer_id, status, updated_at) "
        "FROM gene_disease_associations"
    )
    before = rows(human)
    freed = "withdrawn"
    for _ in range(2):  # upgrade, downgrade, upgrade
        _alembic(url, "upgrade", "0038")
        assert rows(assignments) == {
            live: "assigned",
            confirmed: freed,
            reimported: freed,
            returned: freed,
            half: "completed",
        }
        assert rows(labels) == {
            live: "in_review",
            confirmed: None,
            reimported: None,
            returned: None,
            half: None,
            discussed: "under_discussion",
            orphan: None,
        }
        assert rows(human) == before
        assert user_nullable()
        _alembic(url, "downgrade", "0037")
        assert not user_nullable()
        freed = "declined"  # the older name for a gene returned to the pool; it stays
        assert set(rows(assignments).values()) == {"assigned", "completed", freed}

    # a system event survives the downgrade, unattributed
    _alembic(url, "upgrade", "0038")
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO gene_disease_association_events (association_id, action, reason, "
                "snapshot) SELECT id, 'review_withdraw', 'why', '{}' FROM "
                "gene_disease_associations LIMIT 1"
            )
        )
    _alembic(url, "downgrade", "0037")
    events = "SELECT action, user_id FROM gene_disease_association_events"
    assert rows(events) == {"review_withdraw": None} and user_nullable()
    _alembic(url, "upgrade", "0038")

"""Committed users and genes, so review races can run in real, separate transactions."""

from collections.abc import Callable, Iterator
from dataclasses import dataclass, field

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.models.gene import Gene
from app.models.user import User
from app.services import gene_curator_import as gc
from tests.conftest import get_test_engine
from tests.fixtures.auth import get_or_create_user

GROUP = "neoplasia"
SYMBOLS = ("RACE1", "RACE2", "RACE3")


@dataclass
class Committed:
    session: Callable[[], Session]
    gene_ids: list[int] = field(default_factory=list)
    hgnc_ids: list[str] = field(default_factory=list)
    reviewer_ids: list[int] = field(default_factory=list)
    admin_id: int = 0


@pytest.fixture
def committed() -> Iterator[Committed]:
    engine, session = get_test_engine()
    data = Committed(session=session)
    user_ids: list[int] = []
    try:
        with session() as db:
            known = db.query(User.id).filter(User.username == gc.IMPORT_USERNAME).scalar()
            importer = gc.import_account(db).id
            if known is None:
                user_ids.append(importer)
            for name, role in (
                ("race_adm", "admin"),
                ("race_rev1", "reviewer"),
                ("race_rev2", "reviewer"),
            ):
                user = get_or_create_user(db, name, f"{name}@example.org", "Pw-1!", role)
                user_ids.append(user.id)
                if role == "reviewer":
                    user.clinical_groups = [GROUP]
                    data.reviewer_ids.append(user.id)
                else:
                    data.admin_id = user.id
            for n, symbol in enumerate(SYMBOLS):
                gene = Gene(approved_symbol=symbol, hgnc_id=f"HGNC:9995550{n}")
                db.add(gene)
                db.flush()
                data.gene_ids.append(gene.id)
                data.hgnc_ids.append(gene.hgnc_id)
            db.commit()
        yield data
    finally:
        records = "(SELECT id FROM gene_disease_associations WHERE gene_id = ANY(:genes))"
        with engine.begin() as conn:
            for statement in (
                f"DELETE FROM gda_reviews WHERE association_id IN {records}",
                f"DELETE FROM gene_disease_association_events WHERE association_id IN {records}",
                "DELETE FROM review_assignments WHERE gene_id = ANY(:genes)",
                "DELETE FROM gene_disease_associations WHERE gene_id = ANY(:genes)",
                "DELETE FROM genes WHERE id = ANY(:genes)",
                "DELETE FROM users WHERE id = ANY(:users)",
            ):
                conn.execute(text(statement), {"genes": data.gene_ids, "users": user_ids})

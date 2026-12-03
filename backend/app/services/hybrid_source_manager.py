"""
Hybrid Source CRUD Manager
Handles source-specific operations for DiagnosticPanels and Literature
"""

import asyncio
from abc import ABC, abstractmethod
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.orm import Session, selectinload
from sqlalchemy.orm.attributes import flag_modified

from app.core.cache_service import get_cache_service
from app.core.database import get_db_context, get_thread_pool_executor
from app.core.logging import get_logger
from app.models.gene import GeneEvidence
from app.models.static_sources import StaticEvidenceUpload, StaticSource, StaticSourceAudit
from app.models.user import User
from app.pipeline.sources.unified.diagnostic_panels import DiagnosticPanelsSource

logger = get_logger(__name__)


class HybridSourceManager(ABC):
    """Base class for hybrid source operations"""

    def __init__(self, db: Session):
        self.db = db
        self._executor = get_thread_pool_executor()

    @property
    @abstractmethod
    def source_name(self) -> str:
        """Source name (DiagnosticPanels or Literature)"""
        pass

    @abstractmethod
    async def delete_by_identifier(self, identifier: str, user: str) -> dict[str, Any]:
        """Delete all evidence for given identifier (provider or PMID)"""
        pass

    async def _create_audit_log(self, action: str, details: dict, user: str) -> None:
        """Create audit trail entry"""
        source = (
            self.db.query(StaticSource).filter(StaticSource.source_name == self.source_name).first()
        )

        if not source:
            await logger.warning("StaticSource not found for audit", source_name=self.source_name)
            return

        # Field names as on the model; they had drifted and made every delete raise
        audit = StaticSourceAudit(
            source_id=source.id,
            action=action,
            changes=details,
            user_id=self.db.query(User.id).filter(User.username == user).scalar(),
            performed_at=datetime.now(timezone.utc),
        )
        self.db.add(audit)

    async def _invalidate_gene_caches(self, gene_ids: list[int]) -> None:
        """Invalidate caches for affected genes"""
        cache_service = get_cache_service(self.db)
        await cache_service.clear_namespace("annotations")
        await cache_service.clear_namespace("evidence")

        await logger.info("Invalidated caches for affected genes", gene_count=len(gene_ids))

    async def recalculate_evidence_scores(self) -> None:
        """Refresh scores, then curations, in a thread; call it after the caller's commit."""
        from app.db.safe_sql import refresh_score_views
        from app.pipeline.aggregate import update_all_curations

        def refresh() -> None:
            # Curations copy gene_scores, so the scores must be current first (#367)
            with get_db_context() as db:
                refresh_score_views(db)
                update_all_curations(db)

        await asyncio.get_running_loop().run_in_executor(self._executor, refresh)
        logger.sync_info("Evidence recalculation complete")


class DiagnosticPanelsManager(HybridSourceManager):
    """Manager for DiagnosticPanels source"""

    @property
    def source_name(self) -> str:
        return "DiagnosticPanels"

    async def delete_by_identifier(self, provider_name: str, user: str) -> dict[str, Any]:
        """Delete all evidence from a specific provider"""

        await logger.info("Starting provider deletion", provider=provider_name, user=user)

        # Get all affected genes WITH row-level locking
        stmt = (
            select(GeneEvidence)
            .where(
                GeneEvidence.source_name == self.source_name,
                GeneEvidence.evidence_data["providers"].astext.contains(provider_name),
            )
            .with_for_update()  # CRITICAL: Prevent race conditions
            .options(selectinload(GeneEvidence.gene))
        )

        affected_evidence = self.db.execute(stmt).scalars().all()
        affected_gene_ids = []
        genes_with_evidence_removed = 0
        genes_fully_removed = 0

        for evidence in affected_evidence:
            data = evidence.evidence_data or {}
            providers = set(data.get("providers", []))

            if provider_name not in providers:
                continue

            affected_gene_ids.append(evidence.gene_id)
            # Panels, counts and source_detail follow the remaining providers
            data = DiagnosticPanelsSource.merge_provider_panels(data, {provider_name: None})

            if not data["providers"]:
                # No providers left - delete entire evidence record
                self.db.delete(evidence)
                genes_fully_removed += 1
                await logger.debug(
                    "Removed evidence record",
                    gene_id=evidence.gene_id,
                    symbol=evidence.gene.approved_symbol if evidence.gene else "unknown",
                )
            else:
                evidence.evidence_data = data
                evidence.source_detail = DiagnosticPanelsSource._get_source_detail(data)
                genes_with_evidence_removed += 1

                await logger.debug(
                    "Updated evidence record",
                    gene_id=evidence.gene_id,
                    remaining_providers=data["provider_count"],
                )

        # Create audit log
        await self._create_audit_log(
            action="delete_provider",
            details={
                "provider": provider_name,
                "genes_affected": len(set(affected_gene_ids)),
                "evidence_removed": genes_with_evidence_removed,
                "evidence_deleted": genes_fully_removed,
            },
            user=user,
        )

        # Flush only: the caller commits, so a failed replace upload keeps the old evidence
        self.db.flush()

        # Invalidate caches
        await self._invalidate_gene_caches(list(set(affected_gene_ids)))

        stats = {
            "status": "success",
            "provider": provider_name,
            "genes_affected": len(set(affected_gene_ids)),
            "evidence_updated": genes_with_evidence_removed,
            "evidence_deleted": genes_fully_removed,
        }

        await logger.info("Provider deletion complete", stats=stats)
        return stats


class LiteratureManager(HybridSourceManager):
    """Manager for Literature source"""

    @property
    def source_name(self) -> str:
        return "Literature"

    async def delete_by_identifier(self, pmid: str, user: str) -> dict[str, Any]:
        """Delete all evidence from a specific publication (PMID)"""

        await logger.info("Starting publication deletion", pmid=pmid, user=user)

        # Get all affected genes WITH row-level locking
        stmt = (
            select(GeneEvidence)
            .where(
                GeneEvidence.source_name == self.source_name,
                GeneEvidence.evidence_data["publications"].astext.contains(pmid),
            )
            .with_for_update()  # CRITICAL: Prevent race conditions
            .options(selectinload(GeneEvidence.gene))
        )

        affected_evidence = self.db.execute(stmt).scalars().all()
        affected_gene_ids = []
        genes_with_evidence_removed = 0
        genes_fully_removed = 0

        for evidence in affected_evidence:
            data = evidence.evidence_data or {}
            publications = set(data.get("publications", []))

            if pmid not in publications:
                continue

            publications.discard(pmid)
            affected_gene_ids.append(evidence.gene_id)

            # Remove publication details
            pub_details = data.get("publication_details", {})
            pub_details.pop(pmid, None)

            if not publications:
                # No publications left - delete entire evidence record
                self.db.delete(evidence)
                genes_fully_removed += 1
                await logger.debug(
                    "Removed evidence record",
                    gene_id=evidence.gene_id,
                    symbol=evidence.gene.approved_symbol if evidence.gene else "unknown",
                )
            else:
                # Update without this publication
                data["publications"] = sorted(publications)
                data["publication_count"] = len(publications)
                data["publication_details"] = pub_details
                evidence.evidence_data = data
                flag_modified(evidence, "evidence_data")
                genes_with_evidence_removed += 1

                await logger.debug(
                    "Updated evidence record",
                    gene_id=evidence.gene_id,
                    remaining_publications=len(publications),
                )

        # Create audit log
        await self._create_audit_log(
            action="delete_publication",
            details={
                "pmid": pmid,
                "genes_affected": len(set(affected_gene_ids)),
                "evidence_removed": genes_with_evidence_removed,
                "evidence_deleted": genes_fully_removed,
            },
            user=user,
        )

        # Flush only: the caller commits, so a failed replace upload keeps the old evidence
        self.db.flush()

        # Invalidate caches
        await self._invalidate_gene_caches(list(set(affected_gene_ids)))

        stats = {
            "status": "success",
            "pmid": pmid,
            "genes_affected": len(set(affected_gene_ids)),
            "evidence_updated": genes_with_evidence_removed,
            "evidence_deleted": genes_fully_removed,
        }

        await logger.info("Publication deletion complete", stats=stats)
        return stats


def list_diagnostic_panel_providers(db: Session) -> list[dict[str, Any]]:
    """Public provenance per provider present in the evidence, from its latest completed upload.

    Only scraper provenance is returned: no uploader, user id or file hash.
    """
    providers = db.execute(
        text("SELECT provider_name, gene_count FROM v_diagnostic_panel_providers")
    ).all()
    uploads = (
        db.execute(
            select(StaticEvidenceUpload)
            .join(StaticSource, StaticSource.id == StaticEvidenceUpload.source_id)
            .where(
                StaticSource.source_name == "DiagnosticPanels",
                StaticEvidenceUpload.upload_status == "completed",
            )
            .order_by(StaticEvidenceUpload.id)
        )
        .scalars()
        .all()
    )
    # Upload rows are named after their provider; the last one per provider wins
    latest = {u.evidence_name: u for u in uploads}
    result = []
    for name, gene_count in sorted(providers):
        upload = latest.get(name)
        meta = (upload.upload_metadata if upload else None) or {}
        uploaded = upload and (upload.processed_at or upload.created_at)
        result.append(
            {
                "provider_name": name,
                "main_url": meta.get("main_url"),
                "scraped_at": meta.get("scraped_at"),
                "scraper_version": meta.get("scraper_version"),
                "panels": meta.get("panels") or [],
                "gene_count": gene_count,
                "uploaded_at": uploaded.isoformat() if uploaded else None,
            }
        )
    return result


def get_source_manager(source_name: str, db: Session) -> HybridSourceManager:
    """Factory function to get appropriate manager"""
    if source_name == "DiagnosticPanels":
        return DiagnosticPanelsManager(db)
    elif source_name == "Literature":
        return LiteratureManager(db)
    else:
        raise ValueError(f"Unknown hybrid source: {source_name}")

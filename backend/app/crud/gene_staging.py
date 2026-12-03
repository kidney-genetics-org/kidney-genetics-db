"""
CRUD operations for gene normalization staging
"""

from datetime import datetime, timezone
from typing import Any

from sqlalchemy import case, desc, func
from sqlalchemy.orm import Session

from app.core.exceptions import ResourceConflictError, ValidationError
from app.models.gene import Gene
from app.models.gene_staging import GeneNormalizationLog, GeneNormalizationStaging


class GeneNormalizationStagingCRUD:
    """CRUD operations for gene normalization staging"""

    def create_staging_record(
        self,
        db: Session,
        original_text: str,
        source_name: str,
        normalization_log: dict[str, Any],
        original_data: dict[str, Any] | None = None,
    ) -> GeneNormalizationStaging:
        """Create a staging record, or return the reviewed/pending one for this text (#366)."""
        existing: GeneNormalizationStaging | None = (
            db.query(GeneNormalizationStaging)
            .filter(
                GeneNormalizationStaging.original_text == original_text,
                GeneNormalizationStaging.source_name == source_name,
                # A rejected text stays rejected; it must not reappear as pending every run
                GeneNormalizationStaging.status.in_(["approved", "pending_review", "rejected"]),
            )
            .order_by(GeneNormalizationStaging.status)  # "approved" sorts first
            .first()
        )
        if existing:
            return existing

        # Calculate priority score based on various factors
        priority_score = self._calculate_priority_score(
            original_text, source_name, normalization_log
        )

        # Check if this might be a high-value gene requiring expert review
        requires_expert = self._requires_expert_review(original_text, source_name)

        staging_record = GeneNormalizationStaging(
            original_text=original_text,
            source_name=source_name,
            original_data=original_data or {},
            normalization_log=normalization_log,
            status="pending_review",
            priority_score=priority_score,
            requires_expert_review=requires_expert,
        )

        db.add(staging_record)
        db.commit()
        db.refresh(staging_record)

        return staging_record

    def get_pending_reviews(
        self,
        db: Session,
        limit: int = 50,
        offset: int = 0,
        source_filter: str | None = None,
        requires_expert_review: bool | None = None,
        search: str | None = None,
    ) -> tuple[list[GeneNormalizationStaging], int]:
        """One page of genes pending manual review, ordered by priority, and the total"""

        query = db.query(GeneNormalizationStaging).filter(
            GeneNormalizationStaging.status == "pending_review"
        )

        if source_filter:
            query = query.filter(GeneNormalizationStaging.source_name == source_filter)
        if requires_expert_review is not None:
            query = query.filter(
                GeneNormalizationStaging.requires_expert_review == requires_expert_review
            )
        if search:
            query = query.filter(
                GeneNormalizationStaging.original_text.icontains(search, autoescape=True)
            )

        total = query.count()
        # id breaks priority ties so pages never overlap or skip rows
        result: list[GeneNormalizationStaging] = (
            query.order_by(
                desc(GeneNormalizationStaging.priority_score), GeneNormalizationStaging.id
            )
            .offset(offset)
            .limit(limit)
            .all()
        )
        return result, total

    @staticmethod
    def _pending(db: Session, staging_id: int) -> GeneNormalizationStaging:
        """The record to decide on, locked; only a pending one can be decided (#375)."""
        record: GeneNormalizationStaging | None = (
            db.query(GeneNormalizationStaging)
            .filter(GeneNormalizationStaging.id == staging_id)
            .with_for_update()
            .first()
        )
        if not record:
            raise ValueError(f"Staging record {staging_id} not found")
        if record.status != "pending_review":
            raise ResourceConflictError("Staging record", f"status is '{record.status}'")
        return record

    def approve_staging_record(
        self,
        db: Session,
        staging_id: int,
        approved_symbol: str,
        hgnc_id: str,
        aliases: list[str] | None = None,
        reviewer: str = "system",
        notes: str | None = None,
    ) -> GeneNormalizationStaging:
        """Approve a staging record with manual corrections"""
        staging_record = self._pending(db, staging_id)
        known = db.query(Gene.approved_symbol).filter(Gene.hgnc_id == hgnc_id).scalar()
        if known is not None and known != approved_symbol:
            raise ValidationError(
                field="hgnc_id", reason=f"{hgnc_id} is {known}, not {approved_symbol}"
            )

        staging_record.status = "approved"
        staging_record.reviewed_by = reviewer
        staging_record.reviewed_at = datetime.now(timezone.utc)
        staging_record.review_notes = notes
        staging_record.manual_approved_symbol = approved_symbol
        staging_record.manual_hgnc_id = hgnc_id
        staging_record.manual_aliases = aliases or []
        staging_record.resolution_method = "manual_correction"

        db.add(staging_record)
        db.commit()
        db.refresh(staging_record)

        return staging_record

    def reject_staging_record(
        self, db: Session, staging_id: int, reviewer: str = "system", notes: str | None = None
    ) -> GeneNormalizationStaging:
        """Reject a staging record (not a valid gene)"""
        staging_record = self._pending(db, staging_id)

        staging_record.status = "rejected"
        staging_record.reviewed_by = reviewer
        staging_record.reviewed_at = datetime.now(timezone.utc)
        staging_record.review_notes = notes
        staging_record.resolution_method = "rejected_invalid"

        db.add(staging_record)
        db.commit()
        db.refresh(staging_record)

        return staging_record

    def get_staging_stats(self, db: Session) -> dict[str, Any]:
        """Get statistics about staging records in a single GROUP BY query"""
        rows = (
            db.query(
                GeneNormalizationStaging.source_name,
                GeneNormalizationStaging.status,
                func.count(GeneNormalizationStaging.id),
            )
            .group_by(GeneNormalizationStaging.source_name, GeneNormalizationStaging.status)
            .all()
        )

        total_pending = 0
        total_approved = 0
        total_rejected = 0
        source_stats: dict[str, int] = {}

        for source_name, status, count in rows:
            source_stats.setdefault(source_name, 0)
            if status == "pending_review":
                total_pending += count
                source_stats[source_name] += count
            elif status == "approved":
                total_approved += count
            elif status == "rejected":
                total_rejected += count

        return {
            "total_pending": total_pending,
            "total_approved": total_approved,
            "total_rejected": total_rejected,
            "by_source": source_stats,
        }

    def _calculate_priority_score(
        self, original_text: str, source_name: str, normalization_log: dict[str, Any]
    ) -> int:
        """Calculate priority score for manual review (higher = more important)"""
        score = 0

        # Base score by source reliability
        source_scores = {
            "PanelApp": 100,  # High priority - clinical panels
            "ClinGen": 95,  # High priority - expert curated
            "HPO": 85,  # High priority - phenotype associations
            "GenCC": 80,  # High priority - harmonized data
            "DiagnosticPanels": 75,  # High priority - commercial panels
            "PubTator": 20,  # Lower priority - literature mining
        }
        score += source_scores.get(source_name, 10)

        # Boost score for genes that almost matched
        steps = normalization_log.get("steps", [])
        for step in steps:
            if "HGNC API" in step and "failed" in step:
                score += 20  # Was close to matching
            if "Fuzzy matching" in step and "failed" in step:
                score += 10  # Had some similarity

        # Boost score for clean-looking gene symbols
        if original_text and len(original_text.strip()) > 1:
            clean_text = original_text.strip().upper()
            if clean_text.isalpha() and len(clean_text) >= 2:
                score += 15  # Looks like a real gene symbol

        # Boost score for common gene patterns
        common_patterns = ["PKD", "COL", "HNF", "SLC", "ATP", "UMOD"]
        for pattern in common_patterns:
            if pattern in original_text.upper():
                score += 25

        return min(score, 200)  # Cap at 200

    def _requires_expert_review(self, original_text: str, source_name: str) -> bool:
        """Determine if gene requires expert review"""

        # Clinical sources always need expert review
        if source_name in ["PanelApp", "ClinGen"]:
            return True

        # Known important kidney genes
        important_genes = [
            "PKD1",
            "PKD2",
            "COL4A1",
            "COL4A3",
            "COL4A4",
            "COL4A5",
            "NPHS1",
            "NPHS2",
            "UMOD",
            "HNF1B",
            "ATP6V1B1",
        ]

        for gene in important_genes:
            if gene.lower() in original_text.lower():
                return True

        return False


class GeneNormalizationLogCRUD:
    """CRUD operations for gene normalization logs"""

    def create_log_entry(
        self,
        db: Session,
        original_text: str,
        source_name: str,
        success: bool,
        normalization_log: dict[str, Any],
        approved_symbol: str | None = None,
        hgnc_id: str | None = None,
        final_gene_id: int | None = None,
        staging_id: int | None = None,
        api_calls_made: int = 0,
        processing_time_ms: int | None = None,
    ) -> GeneNormalizationLog:
        """Create a comprehensive log entry for normalization attempt"""

        log_entry = GeneNormalizationLog(
            original_text=original_text,
            source_name=source_name,
            success=success,
            approved_symbol=approved_symbol,
            hgnc_id=hgnc_id,
            normalization_log=normalization_log,
            final_gene_id=final_gene_id,
            staging_id=staging_id,
            api_calls_made=api_calls_made,
            processing_time_ms=processing_time_ms,
        )

        db.add(log_entry)
        db.commit()
        db.refresh(log_entry)

        return log_entry

    def get_normalization_stats(self, db: Session) -> dict[str, Any]:
        """Get normalization success statistics in a single GROUP BY query"""
        rows = (
            db.query(
                GeneNormalizationLog.source_name,
                func.count(GeneNormalizationLog.id),
                func.sum(case((GeneNormalizationLog.success.is_(True), 1), else_=0)),
            )
            .group_by(GeneNormalizationLog.source_name)
            .all()
        )

        total_attempts = 0
        successful_attempts = 0
        source_stats: dict[str, dict[str, Any]] = {}

        for source_name, source_total_raw, source_success_raw in rows:
            source_total = int(source_total_raw or 0)
            source_success = int(source_success_raw or 0)
            total_attempts += source_total
            successful_attempts += source_success
            source_rate = (source_success / source_total * 100) if source_total > 0 else 0
            source_stats[source_name] = {
                "total": source_total,
                "successful": source_success,
                "success_rate": round(source_rate, 1),
            }

        success_rate = (successful_attempts / total_attempts * 100) if total_attempts > 0 else 0

        return {
            "total_attempts": total_attempts,
            "successful_attempts": successful_attempts,
            "success_rate": round(success_rate, 1),
            "by_source": source_stats,
        }


# Create singleton instances
staging_crud = GeneNormalizationStagingCRUD()
log_crud = GeneNormalizationLogCRUD()

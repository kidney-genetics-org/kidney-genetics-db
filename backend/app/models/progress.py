"""
SQLAlchemy models for data source progress tracking
"""

from enum import Enum as PyEnum
from typing import Any

from sqlalchemy import BigInteger, Column, DateTime, Enum, Float, Integer, String, Text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.sql import func

from app.models.base import Base


class SourceStatus(PyEnum):
    """Enumeration for data source status"""

    idle = "idle"
    running = "running"
    completed = "completed"
    failed = "failed"
    paused = "paused"


# How the current_operation of a run starts that stopped without anybody asking for it
INTERRUPTED = "Interrupted"


class DataSourceProgress(Base):
    """Model for tracking data source update progress"""

    __tablename__ = "data_source_progress"

    id = Column(BigInteger, primary_key=True)
    source_name = Column(String, unique=True, nullable=False, index=True)
    status = Column(
        Enum(SourceStatus, native_enum=True, name="source_status"),
        nullable=False,
        default=SourceStatus.idle,
    )

    # Progress tracking
    current_page = Column(Integer, default=0)
    total_pages = Column(Integer, nullable=True)
    current_item = Column(Integer, default=0)
    total_items = Column(Integer, nullable=True)
    items_processed = Column(Integer, default=0)
    items_added = Column(Integer, default=0)
    items_updated = Column(Integer, default=0)
    items_failed = Column(Integer, default=0)
    progress_percentage = Column(Float, default=0.0)

    # Status information
    current_operation = Column(Text, nullable=True)
    error_message = Column(Text, nullable=True)
    last_error_at = Column(DateTime(timezone=True), nullable=True)
    last_successful_item = Column(Text, nullable=True)
    rate_limit_remaining = Column(Integer, nullable=True)
    rate_limit_reset = Column(DateTime(timezone=True), nullable=True)
    progress_metadata = Column("metadata", JSONB, default={})

    # Timestamps
    started_at = Column(DateTime(timezone=True), nullable=True)
    completed_at = Column(DateTime(timezone=True), nullable=True)
    last_update_at = Column(DateTime(timezone=True), server_default=func.now())
    estimated_completion = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    @property
    def paused_by_admin(self) -> bool:
        """Paused on purpose, so only an admin resumes it; an interrupted run goes on by itself."""
        operation = self.current_operation or ""
        # Versions up to 0.36 wrote "Paused (server restarted)" for an interrupted run
        interrupted = operation.startswith((INTERRUPTED, "Paused (server restarted)"))
        return bool(self.status == SourceStatus.paused and not interrupted)

    def to_dict(self) -> dict:
        """Convert to dictionary for API responses"""
        return {
            "source_name": self.source_name,
            "status": self.status.value if isinstance(self.status, SourceStatus) else self.status,
            "progress_percentage": round(self.progress_percentage, 2)
            if self.progress_percentage is not None
            else 0.0,
            "items_processed": self.items_processed,
            "items_added": self.items_added,
            "items_updated": self.items_updated,
            "items_failed": self.items_failed,
            "current_page": self.current_page,
            "total_pages": self.total_pages,
            "current_item": self.current_item,
            "total_items": self.total_items,
            "current_operation": self.current_operation,
            "last_error": self.error_message,
            "started_at": self.started_at.isoformat() if self.started_at else None,
            "completed_at": self.completed_at.isoformat() if self.completed_at else None,
            "last_update_at": self.last_update_at.isoformat() if self.last_update_at else None,
            "estimated_completion": (
                self.estimated_completion.isoformat() if self.estimated_completion else None
            ),
            "metadata": _public_metadata(self.progress_metadata),
        }


def _public_metadata(metadata: dict[str, Any] | None) -> dict[str, Any]:
    """Checkpoint metadata for status/WebSocket payloads: counts, not every gene ID or page."""
    public = dict(metadata or {})
    if isinstance(public.get("gene_ids"), list):
        public["gene_count"] = len(public.pop("gene_ids"))
    if "retry_pages" in public:
        entries = public.pop("retry_pages") or []
        public["retry_page_count"] = sum(len(entry.get("pages") or []) for entry in entries)
    if "interrupted_full" in public:
        public["interrupted_full"] = bool(public["interrupted_full"])
    return public

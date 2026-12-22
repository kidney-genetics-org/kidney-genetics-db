"""
Gene and related models
"""

from sqlalchemy import (
    ARRAY,
    TIMESTAMP,
    BigInteger,
    Column,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import relationship

from app.models.base import Base, TimestampMixin


class Gene(Base, TimestampMixin):
    """Gene master table"""

    __tablename__ = "genes"
    __table_args__ = (
        Index("idx_gene_symbol_upper", text("upper(approved_symbol)")),
        Index(
            "idx_genes_valid_time",
            text("tstzrange(valid_from, valid_to)"),
            postgresql_using="gist",
        ),
    )

    id = Column(BigInteger, primary_key=True)
    hgnc_id = Column(String(50), unique=True, index=True)
    approved_symbol = Column(String(100), nullable=False, index=True)
    aliases: Column[list[str] | None] = Column(ARRAY(Text), default=list)

    # Temporal versioning (SQL:2011 pattern for CalVer releases)
    valid_from = Column(TIMESTAMP(timezone=True), nullable=False, server_default=text("NOW()"))
    valid_to = Column(
        TIMESTAMP(timezone=True), nullable=False, server_default=text("'infinity'::timestamptz")
    )

    # Relationships
    evidence = relationship("GeneEvidence", back_populates="gene", cascade="all, delete-orphan")
    curation = relationship("GeneCuration", back_populates="gene", uselist=False)
    annotations = relationship(
        "GeneAnnotation", back_populates="gene", cascade="all, delete-orphan"
    )

    def __repr__(self) -> str:
        return f"<Gene(symbol='{self.approved_symbol}', hgnc_id='{self.hgnc_id}')>"


class GeneEvidence(Base, TimestampMixin):
    """Evidence for genes from various sources"""

    __tablename__ = "gene_evidence"
    __table_args__ = (
        # source_detail is display text that changes between runs, so it is not part of the key
        UniqueConstraint("gene_id", "source_name", name="uq_gene_evidence_gene_source"),
        Index(
            "idx_gene_evidence_source_detail",
            "source_name",
            "source_detail",
            postgresql_where=text("source_name IN ('DiagnosticPanels', 'Literature')"),
        ),
        Index(
            "idx_gene_evidence_providers_gin",
            text("(evidence_data -> 'providers')"),
            postgresql_using="gin",
            postgresql_where=text("source_name = 'DiagnosticPanels'"),
        ),
        Index(
            "idx_gene_evidence_publications_gin",
            text("(evidence_data -> 'publications')"),
            postgresql_using="gin",
            postgresql_where=text("source_name = 'Literature'"),
        ),
    )

    id = Column(BigInteger, primary_key=True)
    gene_id = Column(BigInteger, ForeignKey("genes.id", ondelete="CASCADE"), nullable=False)
    source_name = Column(String(100), nullable=False, index=True)
    source_detail = Column(String(255))
    evidence_data = Column(JSONB, nullable=False)
    evidence_date = Column(Date)

    # Relationships
    gene = relationship("Gene", back_populates="evidence")

    def __repr__(self) -> str:
        return f"<GeneEvidence(gene_id={self.gene_id}, source='{self.source_name}')>"


class GeneEvidenceDuplicate(Base):
    """Original duplicate rows of a gene and source, archived by migration 0035.

    kept_id is the gene_evidence row that stayed. For uploaded sources (DiagnosticPanels,
    Literature) the others were merged into it and its own original is here too (id = kept_id).
    Nothing writes here since.
    """

    __tablename__ = "gene_evidence_duplicates"

    id = Column(BigInteger, primary_key=True, autoincrement=False)
    gene_id = Column(BigInteger, nullable=False)
    source_name = Column(String(100), nullable=False)
    source_detail = Column(String(255))
    evidence_data = Column(JSONB, nullable=False)
    evidence_date = Column(Date)
    created_at = Column(DateTime(timezone=True), nullable=False)
    updated_at = Column(DateTime(timezone=True), nullable=False)
    kept_id = Column(BigInteger, nullable=False)
    archived_at = Column(DateTime(timezone=True), server_default=func.now(), nullable=False)


class GeneCuration(Base, TimestampMixin):
    """Final curated gene list with aggregated evidence"""

    __tablename__ = "gene_curations"

    id = Column(BigInteger, primary_key=True)
    gene_id = Column(BigInteger, ForeignKey("genes.id"), unique=True, nullable=False)

    # Evidence counts
    evidence_count = Column(Integer, default=0)
    source_count = Column(Integer, default=0)

    # Core kidney genetics fields
    panelapp_panels: Column[list[str] | None] = Column(ARRAY(Text), default=list)
    literature_refs: Column[list[str] | None] = Column(ARRAY(Text), default=list)
    diagnostic_panels: Column[list[str] | None] = Column(ARRAY(Text), default=list)
    hpo_terms: Column[list[str] | None] = Column(ARRAY(Text), default=list)
    pubtator_pmids: Column[list[str] | None] = Column(ARRAY(Text), default=list)

    # Annotations as JSONB
    omim_data = Column(JSONB)
    clinvar_data = Column(JSONB)
    constraint_scores = Column(JSONB)
    expression_data = Column(JSONB)

    # Summary scores
    evidence_score = Column(Float, index=True)
    classification = Column(String(50))

    # Relationships
    gene = relationship("Gene", back_populates="curation")

    def __repr__(self) -> str:
        return f"<GeneCuration(gene_id={self.gene_id}, score={self.evidence_score})>"


class PipelineRun(Base, TimestampMixin):
    """Track pipeline execution history"""

    __tablename__ = "pipeline_runs"

    id = Column(BigInteger, primary_key=True)
    status = Column(String(50), default="running")
    started_at = Column(DateTime(timezone=True))
    completed_at = Column(DateTime(timezone=True))
    stats = Column(JSONB)
    error_log = Column(Text)

    def __repr__(self) -> str:
        return f"<PipelineRun(id={self.id}, status='{self.status}')>"

"""Schemas for expert-reviewed gene-disease association records (#26)."""

import re
from datetime import date, datetime
from typing import Annotated, Any, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)

from app.models.gene_disease_association import (
    CLINICAL_GROUPS,
    MENDELIAN_STRENGTHS,
    MOI_TERMS,
    SUSCEPTIBILITY_STRENGTHS,
)

EvidenceStrength = Literal[MENDELIAN_STRENGTHS + SUSCEPTIBILITY_STRENGTHS]  # type: ignore[valid-type]
AssociationStatus = Literal["draft", "in_review", "published"]
RelationshipType = Literal["mendelian", "susceptibility"]
Source = Literal["kgdb", "gene_curator"]
Moi = Literal[tuple(MOI_TERMS)]  # type: ignore[valid-type]

_DISEASE_ID = re.compile(r"^(MONDO:\d{7}|OMIM:\d{6})$")
_PMID = re.compile(r"^(?:PMID:)?0*([1-9]\d{0,8})$")  # no PMID 0, no zero-padded duplicates


def _disease_id(value: str) -> str:
    value = value.strip().upper()
    if value.startswith("HP:"):
        raise ValueError(
            "HPO identifiers describe phenotypes, not diseases; use a MONDO or OMIM identifier"
        )
    if not _DISEASE_ID.match(value):
        raise ValueError("disease_id must be MONDO:NNNNNNN (7 digits) or OMIM:NNNNNN (6 digits)")
    return value


def _citations(values: list[str]) -> list[str]:
    normalised: list[str] = []
    for raw in values:
        match = _PMID.match(raw.strip().upper().replace(" ", ""))
        if not match:
            raise ValueError(f"invalid PMID '{raw}': use digits or PMID:digits")
        pmid = f"PMID:{match.group(1)}"
        if pmid not in normalised:
            normalised.append(pmid)
    return normalised


def _http_link(value: str) -> str:
    # Rendered as a link: anything but http(s) (javascript:, data:, ...) is refused
    if not re.match(r"^https?://\S+$", value):
        raise ValueError("links must start with http:// or https://")
    return value


DiseaseId = Annotated[str, AfterValidator(_disease_id)]
DiseaseName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)]
Citations = Annotated[list[str], Field(max_length=100), AfterValidator(_citations)]
Summary = Annotated[str, Field(max_length=4000)]
OddsRatio = Annotated[float, Field(gt=0, allow_inf_nan=False)]
HttpLink = Annotated[str, Field(max_length=2000), AfterValidator(_http_link)]


def _text(max_length: int, min_length: int = 0) -> Any:
    return Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=min_length, max_length=max_length)
    ]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Scores(_Strict):
    genetic: float | None = Field(None, ge=0, le=100)
    experimental: float | None = Field(None, ge=0, le=100)
    association: float | None = Field(None, ge=0, le=100)  # susceptibility studies (#473)
    total: float | None = Field(None, ge=0, le=100)


class RecommendedTranscript(_Strict):
    refseq: Annotated[str, Field(pattern=r"^NM_\d+\.\d+$")] | None = None
    ensembl: Annotated[str, Field(pattern=r"^ENST\d{11}\.\d+$")] | None = None
    mane_status: Literal["select", "plus_clinical", "none", "not_checked"]
    legacy_transcript: _text(50) | None = None
    numbering_conversion: _text(500) | None = None
    verified_via: _text(300) | None = None  # tool and field the transcript was checked in


class DetectabilityTool(_Strict):
    name: _text(100, 1)
    url: HttpLink | None = None
    pmid_or_doi: _text(100) | None = None


class Detectability(_Strict):
    challenge: _text(300, 1)
    share_of_variants: _text(100) | None = None
    affected_variants: _text(300) | None = None
    methods: Annotated[list[_text(50, 1)], Field(max_length=20)] = []
    tools: Annotated[list[DetectabilityTool], Field(max_length=10)] = []
    negative_report_does_not_exclude: bool = False
    sources: Annotated[list[_text(300, 1)], Field(max_length=10)] = []


class Verified(_Strict):
    method: Literal["fetched", "api", "captcha_title_only"]
    date: date


class Resource(_Strict):
    type: Literal["patient_organisation", "registry", "variant_database", "guideline", "other"]
    name: _text(200, 1)
    url: HttpLink
    language: _text(20) | None = None
    audiences: Annotated[list[_text(50, 1)], Field(max_length=10)] = []
    maintainer: _text(200) | None = None
    conflict_of_interest: _text(500) | None = None
    country_or_scope: _text(100) | None = None
    verified: Verified


class Diagnostics(_Strict):
    """Non-scoring clinical diagnostics section (#439); never feeds a score."""

    recommended_transcript: RecommendedTranscript | None = None
    detectability: Annotated[list[Detectability], Field(max_length=20)] = []
    # Free text for the whole list, e.g. "standard short-read testing adequate" when it is empty
    detectability_note: _text(500) | None = None
    resources: Annotated[list[Resource], Field(max_length=50)] = []


ClinicalGroupKey = Literal[CLINICAL_GROUPS]  # type: ignore[valid-type]


class ClinicalGroup(_Strict):
    """Curated kidney clinical group of the entity; descriptive, never scores."""

    primary: ClinicalGroupKey
    secondary: Annotated[list[ClinicalGroupKey], Field(max_length=6)] = []
    rationale: _text(400) | None = None

    @model_validator(mode="after")
    def _distinct(self) -> "ClinicalGroup":
        if self.primary in self.secondary or len(set(self.secondary)) != len(self.secondary):
            raise ValueError("secondary groups must be distinct and differ from the primary")
        return self


def _pmid(value: str) -> str:
    return _citations([value])[0]


class SourceChecked(_Strict):
    """A source Gene Curator checked for a kidney gene-disease association (#535)."""

    source: Literal["clingen", "gencc", "omim", "hpo", "genereviews", "literature", "other"]
    finding: _text(2000) | None = None
    record_ids: Annotated[list[_text(100, 1)], Field(max_length=50)] = []
    pmid: Annotated[str, AfterValidator(_pmid)] | None = None
    evidence_quote: _text(2000) | None = None


class NonKidneyEntity(_Strict):
    """A disease of the gene outside the kidney; kidney_phenotype_via says how a kidney
    phenotype can still arise (e.g. a contiguous deletion with a kidney gene)."""

    disease_name: DiseaseName
    mondo_id: Annotated[str, Field(pattern=r"^MONDO:\d{7}$")] | None = None
    mode_of_inheritance: _text(100) | None = None
    note: _text(2000) | None = None
    kidney_phenotype_via: _text(500) | None = None


class NoAssociationResponse(BaseModel):
    """Gene Curator found no primary kidney gene-disease association for the gene (#535)."""

    id: int
    gene_symbol: str
    rationale: str
    evidence_summary: str | None = None
    sources_checked: list[SourceChecked]
    non_kidney_entities: list[NonKidneyEntity]
    methodology: str | None = None
    methodology_version: str | None = None
    source: Literal["gene_curator"] = "gene_curator"
    external_id: str
    external_url: str
    external_curator: str | None = None
    external_reviewer: str | None = None
    ai_agents: list[str] | None = None
    approval_kind: Literal["human", "ai"]
    approval_model: str | None = None
    approved_at: datetime | None = None
    updated_at: datetime


def check_classification(relationship_type: str, strength: str) -> None:
    allowed = MENDELIAN_STRENGTHS if relationship_type == "mendelian" else SUSCEPTIBILITY_STRENGTHS
    if strength not in allowed:
        raise ValueError(
            f"'{strength}' is not a {relationship_type} classification; use one of: "
            + ", ".join(allowed)
        )


def check_provenance(source: str, external_id: str | None, external_url: str | None) -> None:
    if source == "gene_curator" and not (external_id and external_url):
        raise ValueError("a Gene Curator record needs external_id and external_url")


def check_risk_allele(relationship_type: str, risk_allele: str | None) -> None:
    if risk_allele and relationship_type != "susceptibility":
        raise ValueError("risk_allele is only for a susceptibility association")


def check_odds_ratio(
    relationship_type: str, value: float | None, low: float | None, high: float | None
) -> None:
    if value is None and low is None and high is None:
        return
    if relationship_type != "susceptibility":
        raise ValueError("odds_ratio is only for a susceptibility association")
    if value is None or (low is None) != (high is None):
        raise ValueError("odds_ratio: give the value, and both 95% CI bounds or neither")
    if low is not None and high is not None and not low <= value <= high:
        raise ValueError("odds_ratio must lie within its 95% CI")


ADOPTED = "ClinGen gene-disease validity (adopted)"


def check_citations(citations: list[str], adopted_clingen: Any, methodology: str | None) -> None:
    # Only an adoption may cite nothing: ClinGen holds its evidence. Our own curation cites PMIDs.
    if not citations and (adopted_clingen is None or methodology != ADOPTED):
        raise ValueError("citations: give at least one PMID")


class AdoptedClinGen(_Strict):
    """ClinGen's classification of the entity: adopted (GC #105) or cited beside our own curation."""

    id: _text(200, 1)  # CGGV assertion id
    classification: _text(40, 1)
    expert_panel: _text(200, 1)
    classified_date: date | None = None
    url: HttpLink


class _Provenance(BaseModel):
    """Fields shared by create and update (#437)."""

    # SysNDD guard: reject unknown raw fields (e.g. human_reviewed_at, approval_kind, review_state)
    model_config = ConfigDict(extra="forbid")

    moi: Moi | None = None
    risk_allele: _text(255, 1) | None = None  # e.g. "rs4664308 A"; susceptibility only
    odds_ratio: OddsRatio | None = None  # headline OR of the risk allele, with optional 95% CI
    odds_ratio_ci_low: OddsRatio | None = None
    odds_ratio_ci_high: OddsRatio | None = None
    # why the final class departs from the point model or ClinGen (not part of the synopsis)
    classification_rationale: _text(2000, 1) | None = None
    methodology: _text(100, 1) | None = None
    methodology_version: _text(50, 1) | None = None
    external_id: _text(100, 1) | None = None
    external_url: HttpLink | None = None
    external_curator: _text(255, 1) | None = None
    external_reviewer: _text(255, 1) | None = None
    scores: Scores | None = None
    diagnostics: Diagnostics | None = None
    evidence_data: dict[str, Any] | None = None
    clinical_group: ClinicalGroup | None = None


class AssociationCreate(_Provenance):
    gene_symbol: str = Field(..., min_length=1, max_length=100)
    disease_id: DiseaseId
    disease_name: DiseaseName
    relationship_type: RelationshipType = "mendelian"
    evidence_strength: EvidenceStrength
    citations: Citations
    evidence_summary: Summary | None = None
    source: Source = "kgdb"
    # Set only by the Gene Curator import; such a record may have no PMIDs
    adopted_clingen: AdoptedClinGen | None = None
    # Software agents Gene Curator credits for the evidence (import only)
    ai_agents: Annotated[list[_text(100, 1)], Field(min_length=1, max_length=10)] | None = None

    @model_validator(mode="after")
    def _consistent(self) -> "AssociationCreate":
        check_classification(self.relationship_type, self.evidence_strength)
        check_provenance(self.source, self.external_id, self.external_url)
        check_citations(self.citations, self.adopted_clingen, self.methodology)
        check_risk_allele(self.relationship_type, self.risk_allele)
        check_odds_ratio(
            self.relationship_type, self.odds_ratio, self.odds_ratio_ci_low, self.odds_ratio_ci_high
        )
        if (self.adopted_clingen or self.ai_agents) and self.source != "gene_curator":
            raise ValueError("adopted_clingen and ai_agents are only for Gene Curator imports")
        return self


class AssociationUpdate(_Provenance):
    """Partial update of a draft; the gene is fixed once created.

    Classification and provenance consistency is checked by the service on the merged record.
    """

    disease_id: DiseaseId | None = None
    disease_name: DiseaseName | None = None
    relationship_type: RelationshipType | None = None
    evidence_strength: EvidenceStrength | None = None
    citations: Citations | None = None
    evidence_summary: Summary | None = None
    source: Source | None = None

    @model_validator(mode="after")
    def _required_not_null(self) -> "AssociationUpdate":
        # Omit a field to keep it; optional fields may be cleared with null
        for name in self.model_fields_set & _REQUIRED:
            if getattr(self, name) is None:
                raise ValueError(f"{name} must not be null")
        return self


_REQUIRED = {
    "disease_id",
    "disease_name",
    "relationship_type",
    "evidence_strength",
    "citations",
    "source",
}


class ReviewDecision(BaseModel):
    """The version the reviewer looked at; a record changed since then answers 409."""

    expected_updated_at: datetime


class AssociationResponse(BaseModel):
    id: int
    gene_id: int
    gene_symbol: str
    disease_id: str
    disease_name: str
    relationship_type: RelationshipType
    evidence_strength: EvidenceStrength
    moi: str | None = None
    moi_label: str | None = None
    risk_allele: str | None = None
    odds_ratio: float | None = None
    odds_ratio_ci_low: float | None = None
    odds_ratio_ci_high: float | None = None
    methodology: str | None = None
    methodology_version: str | None = None
    citations: list[str]
    evidence_summary: str | None = None
    classification_rationale: str | None = None
    source: Source
    external_id: str | None = None
    external_url: str | None = None
    external_curator: str | None = None
    external_reviewer: str | None = None
    scores: dict[str, Any] | None = None
    diagnostics: dict[str, Any] | None = None
    evidence_data: dict[str, Any] | None = None
    clinical_group: dict[str, Any] | None = None
    adopted_clingen: dict[str, Any] | None = None
    ai_agents: list[str] | None = None
    status: AssociationStatus
    curator_id: int
    reviewer_id: int | None = None
    created_at: datetime
    updated_at: datetime
    submitted_at: datetime | None = None
    reviewed_at: datetime | None = None
    published_at: datetime | None = None
    # A Gene Curator import no KGDB curator has edited: any curator may act on it (#448)
    imported_unclaimed: bool = False
    # Who approved a Gene Curator import there (#639); "ai" without human_reviewed_at is
    # published but pending a KGDB human review
    approval_kind: Literal["human", "ai"] | None = None
    approval_model: str | None = None
    human_reviewed_at: datetime | None = None
    human_reviewer_name: str | None = None
    human_reviewer_orcid: str | None = None
    human_reviewer_affiliation: str | None = None
    review_state: Literal["in_review", "changes_requested", "under_discussion"] | None = None
    # List responses only (#539): the gene's published associations, and other genes whose
    # published susceptibility records name the same risk allele (shared evidence)
    gene_association_count: int | None = None
    shared_risk_allele_genes: list[str] = []

    model_config = ConfigDict(from_attributes=True)


class AssociationList(BaseModel):
    data: list[AssociationResponse]
    meta: dict[str, int]
    # With gene_symbol on the public list: Gene Curator's "no primary kidney association"
    # assessment, only while the gene has no published association (#535)
    no_association: NoAssociationResponse | None = None

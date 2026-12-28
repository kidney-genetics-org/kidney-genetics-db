"""One-shot import of an uploaded Gene Curator export as KGDB drafts (#448).

Curations made in Gene Curator are exported once and uploaded here; from then on they
live and are edited only in KGDB, and Gene Curator never updates or retracts them. KGDB
never calls Gene Curator. The upload must match the pinned export v1 schema
(backend/contract/gene_curator_export.snapshot.json); fields added within v1 are ignored.

Each row becomes a draft authored by the inactive `gene-curator-import` account, so one
KGDB curator can take it over, submit and publish it. A curation_id already imported is
skipped. Unknown classes, MOIs and relationship types are rejected, not guessed. A row only
an AI approved in Gene Curator (#639) is published at once and marked pending a KGDB human review.
"""

import json
import re
import secrets
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import UUID

from pydantic import BaseModel
from pydantic import ValidationError as PydanticValidationError
from sqlalchemy.exc import DataError, IntegrityError
from sqlalchemy.orm import Session

from app.core.exceptions import ResourceConflictError
from app.core.exceptions import ValidationError as DomainValidationError
from app.core.logging import get_logger
from app.core.security import get_password_hash
from app.models.gene import Gene
from app.models.gene_disease_association import CLINICAL_GROUPS, MOI_TERMS
from app.models.gene_disease_association import GeneDiseaseAssociation as GDA
from app.models.gene_disease_association import GeneDiseaseAssociationEvent as Event
from app.models.gene_disease_association import GeneNoAssociationAssessment as Assessment
from app.models.user import User
from app.schemas.gene_disease_association import (
    ADOPTED,
    AssociationCreate,
    ClinicalGroup,
    Detectability,
    Diagnostics,
    NonKidneyEntity,
    RecommendedTranscript,
    Resource,
    SourceChecked,
)
from app.services.gene_disease_association_service import (
    BOOKKEEPING_FIELDS,
    IMPORT_USERNAME,
    _commit_unique,
    changed_fields,
    restart_review,
    same_entity,
)

logger = get_logger(__name__)

SNAPSHOT = Path(__file__).resolve().parents[2] / "contract" / "gene_curator_export.snapshot.json"
SCHEMAS: dict[str, Any] = json.loads(SNAPSHOT.read_text())["schemas"]
MAX_UPLOAD = 20 * 1024 * 1024
SOURCE = "gene_curator"
IMPORT = "gc_import"
REPLACE = "gc_reimport"
METADATA = "gc_metadata"
# Gene Curator class keys (trimmed, lowercase, spaces/hyphens as underscores) -> KGDB classes
CLASSES = {
    "mendelian": {
        "definitive": "Definitive",
        "strong": "Strong",
        "moderate": "Moderate",
        "limited": "Limited",
        "disputed": "Disputed",
        "refuted": "Refuted",
        "no_known": "No Known Disease Relationship",
        "no_known_disease_relationship": "No Known Disease Relationship",  # the label as a key
    },
    # KGDB's SUSCEPTIBILITY_STRENGTHS (#473)
    "susceptibility": {
        "established": "Established association",
        "likely": "Likely association",
        "uncertain": "Uncertain association",
        "refuted": "Refuted association",
    },
}
# A gene-level "no primary kidney association" assessment (#535): its own table, no disease
NO_ASSOCIATION = "no_association"
NO_ASSOCIATION_CLASS = "no_primary_kidney_association"
SCOPE = "kidney-genetics"  # the only Gene Curator scope KGDB imports
MOI_ROOT = "HP:0000005"  # HPO "Mode of inheritance": no particular mode
UNDETERMINED_MOI = {
    "",
    "undetermined",
    MOI_ROOT.lower(),
}  # GC #619 may send the HPO root  # moi_hpo_id is null for these; anything else is unmapped


def _parses(parse: Callable[[str], Any]) -> Callable[[str], bool]:
    def check(value: str) -> bool:
        try:
            parse(value)
            return True
        except ValueError:
            return False

    return check


_TYPES: dict[str, Callable[[Any], bool]] = {
    "string": lambda v: isinstance(v, str),
    "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
    "number": lambda v: isinstance(v, int | float) and not isinstance(v, bool),
    "boolean": lambda v: isinstance(v, bool),
    "null": lambda v: v is None,
    "object": lambda v: isinstance(v, dict),
    "array": lambda v: isinstance(v, list),
}
_FORMATS = {"uuid": _parses(UUID), "date-time": _parses(datetime.fromisoformat)}


def schema_errors(value: Any, schema: dict[str, Any], path: str = "$") -> list[str]:
    """Check value against the pinned schema: the JSON Schema subset its OpenAPI uses.

    Undeclared properties pass (additive v1 fields)."""
    if "$ref" in schema:
        return schema_errors(value, SCHEMAS[schema["$ref"].rsplit("/", 1)[1]], path)
    if "anyOf" in schema:
        if any(not schema_errors(value, option, path) for option in schema["anyOf"]):
            return []
        return [f"{path}: matches no allowed type"]
    if "const" in schema and value != schema["const"]:
        return [f"{path}: must be {schema['const']!r}"]
    if "enum" in schema and value not in schema["enum"]:
        return [f"{path}: must be one of {schema['enum']}"]
    kind = schema.get("type")
    if kind and not _TYPES[kind](value):
        return [f"{path}: expected {kind}"]
    if kind == "string" and "\x00" in value:  # PostgreSQL text cannot hold it
        return [f"{path}: NUL is not allowed"]
    fmt = schema.get("format", "")
    if kind == "string" and fmt in _FORMATS and not _FORMATS[fmt](value):
        return [f"{path}: not a {fmt}"]
    if kind == "array":
        item = schema.get("items", {})
        return [e for i, v in enumerate(value) for e in schema_errors(v, item, f"{path}[{i}]")]
    if kind == "object":
        errors = [f"{path}.{k}: required" for k in schema.get("required", []) if k not in value]
        for key, sub in schema.get("properties", {}).items():
            if key in value:
                errors += schema_errors(value[key], sub, f"{path}.{key}")
        return errors
    return []


def parse_export(content: bytes) -> list[dict[str, Any]]:
    """The rows of an uploaded export page, or list of pages; 422 unless it matches v1."""
    if len(content) > MAX_UPLOAD:
        raise DomainValidationError("file", f"larger than {MAX_UPLOAD // 2**20} MB")
    try:
        doc = json.loads(content)
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as e:
        raise DomainValidationError("file", f"not JSON ({e})") from e
    pages = doc if isinstance(doc, list) else [doc]
    page_schema = {"$ref": "#/components/schemas/CurationExportPage"}
    errors = [e for i, p in enumerate(pages) for e in schema_errors(p, page_schema, f"$[{i}]")]
    if errors:
        shown = "; ".join(errors[:20]) + (
            f"; ... {len(errors) - 20} more" if len(errors) > 20 else ""
        )
        raise DomainValidationError(
            "file", f"not a Gene Curator export v1: {shown}", context={"errors": errors[:20]}
        )
    return [item for page in pages for item in page["items"]]


def import_account(db: Session) -> User:
    """The inactive author of imported drafts; it cannot log in (random, discarded password)."""
    user = db.query(User).filter(User.username == IMPORT_USERNAME).first()
    if user is None:
        new = User(
            username=IMPORT_USERNAME,
            email=f"{IMPORT_USERNAME}@kidney-genetics.local",
            full_name="Gene Curator import",
            hashed_password=get_password_hash(secrets.token_urlsafe(32)),
            role="viewer",
            is_active=False,
        )
        db.add(new)
        try:
            db.commit()
        except IntegrityError:  # a concurrent upload created it first
            db.rollback()
        user = db.query(User).filter(User.username == IMPORT_USERNAME).one()
    if user.is_active or user.role != "viewer":
        raise ResourceConflictError("User", f"{IMPORT_USERNAME} must be an inactive viewer account")
    return user


def _key(value: Any) -> str:
    return str(value or "").strip().lower().replace(" ", "_").replace("-", "_")


def _clean(value: Any) -> Any:
    """Drop blank optional keys (null or "") before validating, as Gene Curator advises."""
    if isinstance(value, dict):
        return {k: _clean(v) for k, v in value.items() if v is not None and v != ""}
    if isinstance(value, list):
        return [_clean(v) for v in value]
    return value


def _known(model: type[BaseModel], data: dict[str, Any], path: str, dropped: list[str]) -> Any:
    """Keep the keys KGDB's strict Diagnostics schema has; report the rest."""
    dropped += [f"{path}.{k}" for k in data if k not in model.model_fields]
    return {k: v for k, v in data.items() if k in model.model_fields}


def _tool(text: Any) -> dict[str, Any] | None:
    """`name | url | pmid_or_doi` evidence-table text -> KGDB DetectabilityTool."""
    if not isinstance(text, str):
        raise ValueError("evidence.diagnostics.detectability[].tools[] must be text")
    name, url, ref = ([part.strip() for part in text.split(" | ")] + ["", ""])[:3]
    return {"name": name, "url": url or None, "pmid_or_doi": ref or None} if name else None


def _source(source: Any) -> Any:
    """GC stores a source as text or as {kind, id}; KGDB keeps text ("PMID:1", a URL)."""
    if isinstance(source, dict) and source.get("id"):
        return f"PMID:{source['id']}" if source.get("kind") == "pmid" else str(source["id"])
    return source  # anything else fails the Diagnostics check as before


TRANSCRIPT = ".diagnostics.recommended_transcript"
# An agent's working notes (tools, endpoints, fetch problems) are not public text
_WORKING_NOTE = re.compile(
    r"(?i:\b(?:webfetch|captcha|genefoundry|pubtator|e-?utilities|endpoint|mcp (?:server|tool|call)s?|"
    r"not retrieved|could not (?:be )?(?:read|fetch(?:ed)?|access(?:ed)?|retrieved?))\b)"
    # "MCP" alone is a gene product (CD46 = membrane cofactor protein): only lowercase mcp counts
    r"|\bmcp\b|\b(?:REST|API)\b|\b[a-z]+_get_[a-z_]+\b"
)


def public_text(text: Any, path: str, dropped: list[str]) -> Any:
    """Drop sentences that read as an agent's working notes; None when nothing is left."""
    if not isinstance(text, str):
        return text
    sentences = re.split(r"(?<=[.!?])\s+", text.strip())
    kept = [s for s in sentences if not _WORKING_NOTE.search(s)]
    if len(kept) < len(sentences):
        dropped.append(f"{path} (working note)")
    return " ".join(kept) or None


def _shaped(value: Any, kind: type, path: str) -> Any:
    """The evidence is free JSON in the export: check each part before reshaping it."""
    if not isinstance(value, kind):
        raise ValueError(f"evidence{path} must be a{'n object' if kind is dict else ' list'}")
    return value


def _diagnostics(evidence: dict[str, Any], dropped: list[str]) -> dict[str, Any] | None:
    """Reshape evidence.diagnostics per Gene Curator's KGDB mapping (kidney-genetics/README)."""
    notes = _clean(_shaped(evidence.get("diagnostics_notes") or {}, dict, ".diagnostics_notes"))
    raw = _clean(_shaped(evidence.get("diagnostics") or {}, dict, ".diagnostics"))
    note = public_text(notes.pop("detectability_note", None), "detectability_note", dropped)
    if note:
        raw["detectability_note"] = note
    # transcript_verified_via is the agent's lookup trail, not reader content: reported as dropped
    dropped += [f"diagnostics_notes.{k}" for k in notes]
    if not raw:
        return None
    out = _known(Diagnostics, raw, "diagnostics", dropped)
    if transcript := out.get("recommended_transcript"):
        transcript = {"mane_status": "not_checked", **_shaped(transcript, dict, TRANSCRIPT)}
        out["recommended_transcript"] = _known(
            RecommendedTranscript, transcript, TRANSCRIPT[1:], dropped
        )
        if out["recommended_transcript"].pop("verified_via", None):
            dropped.append("diagnostics.recommended_transcript.verified_via")
    else:
        out.pop("recommended_transcript", None)  # every key blank
    rows = []
    for row in _shaped(out.get("detectability", []), list, ".diagnostics.detectability"):
        path = "diagnostics.detectability[]"
        row = _known(Detectability, _shaped(row, dict, f".{path}"), path, dropped)
        tools = _shaped(row.get("tools", []), list, f".{path}.tools")
        row["tools"] = [t for t in map(_tool, tools) if t]
        sources = _shaped(row.get("sources", []), list, f".{path}.sources")
        row["sources"] = [_source(s) for s in sources]
        rows.append(row)
    resources = []
    for resource in _shaped(out.get("resources", []), list, ".diagnostics.resources"):
        resource = dict(_shaped(resource, dict, ".diagnostics.resources[]"))
        verified = {"method": resource.pop("verified_method", None)}
        verified["date"] = resource.pop("verified_date", None)
        resource["verified"] = verified
        resources.append(_known(Resource, resource, "diagnostics.resources[]", dropped))
    return {**out, "detectability": rows, "resources": resources}


def _clinical_group(evidence: dict[str, Any], dropped: list[str]) -> dict[str, Any] | None:
    """evidence.clinical_group -> KGDB clinical_group; a malformed one is dropped, never fatal."""
    raw = _clean(_shaped(evidence.get("clinical_group") or {}, dict, ".clinical_group"))
    if not raw.get("primary"):
        if raw:
            dropped.append("clinical_group (no primary group)")
        return None
    raw["rationale"] = public_text(raw.get("rationale"), "clinical_group.rationale", dropped)
    order = {g: i for i, g in enumerate(CLINICAL_GROUPS)}
    raw["secondary"] = sorted(
        {g for g in raw.get("secondary") or [] if g != raw["primary"]},
        key=lambda g: (order.get(g, len(order)), str(g)),
    )
    try:
        return ClinicalGroup(**raw).model_dump(exclude_none=True)
    except PydanticValidationError as e:
        dropped.append(f"clinical_group ({'; '.join(_reasons(e))})")
        return None


_EXTRACTED_EVIDENCE_KEYS = frozenset(
    {
        "diagnostics",
        "diagnostics_notes",
        "clinical_group",
        "evidence_summary",
        "lumping_splitting",
        "lumping_splitting_applicable",
        "lumping_splitting_decision",
        "lumping_splitting_rationale",
        "replaced_mondo_id",
        "replaced_mondo_ids",
    }
)
_NOTE_EVIDENCE_KEYS = frozenset({"reported_not_scored", "context_notes", "reviewer_flags"})


def _norm_mondo(raw: Any) -> str | None:
    if isinstance(raw, dict):
        raw = raw.get("id") or raw.get("mondo_id") or raw.get("value")
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip().upper().replace("_", ":")
    return cleaned or None


def _lumping_splitting(
    item: dict[str, Any], evidence: dict[str, Any], dropped: list[str]
) -> dict[str, Any] | None:
    """Extract and sanitize precuration lumping/splitting decision & rationale."""
    raw = item.get("lumping_splitting")
    nested = raw if isinstance(raw, dict) else {}
    if not nested:
        ev_ls = evidence.get("lumping_splitting")
        if isinstance(ev_ls, dict):
            nested = ev_ls
        elif isinstance(evidence.get("entity_definition"), dict):
            ed_ls = evidence["entity_definition"].get("lumping_splitting")
            if isinstance(ed_ls, dict):
                nested = ed_ls

    raw_applicable = nested.get("applicable")
    if raw_applicable is None:
        raw_applicable = evidence.get("lumping_splitting_applicable")
    applicable = raw_applicable if isinstance(raw_applicable, bool) else None

    raw_decision = nested.get("decision") or evidence.get("lumping_splitting_decision")
    decision = (
        raw_decision.strip().lower()
        if isinstance(raw_decision, str) and raw_decision.strip()
        else None
    )

    raw_rationale = nested.get("rationale") or evidence.get("lumping_splitting_rationale")
    rationale = public_text(raw_rationale, "lumping_splitting.rationale", dropped)
    if not isinstance(rationale, str):
        rationale = None

    raw_replaced = (
        nested.get("replaced_mondo_ids")
        or nested.get("replaced_mondo_id")
        or evidence.get("replaced_mondo_ids")
        or evidence.get("replaced_mondo_id")
    )
    entries = [raw_replaced] if isinstance(raw_replaced, str | dict) else raw_replaced
    replaced: list[str] = []
    if isinstance(entries, list):
        for entry in entries:
            curie = _norm_mondo(entry)
            if curie and curie not in replaced:
                replaced.append(curie)

    raw_precuration_url = item.get("precuration_url") or nested.get("precuration_url")
    precuration_url = (
        raw_precuration_url.strip()
        if isinstance(raw_precuration_url, str) and raw_precuration_url.strip()
        else None
    )

    if (
        applicable is None
        and decision is None
        and rationale is None
        and not replaced
        and precuration_url is None
    ):
        return None

    out: dict[str, Any] = {}
    if applicable is not None:
        out["applicable"] = applicable
    if decision is not None:
        out["decision"] = decision
    if rationale is not None:
        out["rationale"] = rationale
    if replaced:
        out["replaced_mondo_ids"] = replaced
    if precuration_url is not None:
        out["precuration_url"] = precuration_url
    return out


def _evidence_data(
    item: dict[str, Any], evidence: dict[str, Any], dropped: list[str]
) -> dict[str, Any] | None:
    """Keep the full structured curation evidence rows and score trace for review & display."""
    out: dict[str, Any] = {}
    for key, val in evidence.items():
        if key in _EXTRACTED_EVIDENCE_KEYS:
            continue
        if key in _NOTE_EVIDENCE_KEYS and isinstance(val, str):
            cleaned_note = public_text(val, f"evidence.{key}", dropped)
            if cleaned_note:
                out[key] = cleaned_note
            continue
        cleaned = _clean(val)
        if cleaned not in (None, {}, []):
            out[key] = cleaned

    ls = _lumping_splitting(item, evidence, dropped)
    if ls:
        out["lumping_splitting"] = ls

    raw_scores = item.get("scores")
    if isinstance(raw_scores, dict):
        cleaned_scores = _clean(raw_scores)
        if cleaned_scores:
            out["score_trace"] = cleaned_scores

    evidence_lines = item.get("evidence_lines")
    if isinstance(evidence_lines, list) and evidence_lines:
        cleaned_lines = _clean(evidence_lines)
        if cleaned_lines:
            out["evidence_lines"] = cleaned_lines

    return out or None


def _values(item: dict[str, Any], dropped: list[str]) -> dict[str, Any]:
    """Map an export row to KGDB fields; ValueError for anything KGDB cannot hold as is."""
    if item["scope_name"] != SCOPE:
        raise ValueError(f"scope {item['scope_name']!r} is not {SCOPE!r}")
    if item["status"] != "active":
        raise ValueError(
            f"curation is {item['status']} in Gene Curator ({item.get('archive_reason')})"
        )
    relationship = item.get("relationship_type") or "mendelian"
    if relationship not in CLASSES:
        raise ValueError(f"unknown relationship_type {relationship!r}")
    strength = CLASSES[relationship].get(_key(item.get("final_classification")))
    if not item.get("final_classification"):
        raise ValueError("no final classification: not yet approved in Gene Curator")
    if strength is None:
        raise ValueError(
            f"classification {item.get('final_classification')!r} is not a {relationship} "
            f"class KGDB supports ({', '.join(CLASSES[relationship])})"
        )
    moi = item.get("moi_hpo_id")
    if moi and moi.upper() == MOI_ROOT:  # GC #614: "undetermined" exports the HPO root term
        moi = None
    if moi is None and _key(item.get("mode_of_inheritance")) not in UNDETERMINED_MOI:
        raise ValueError(f"mode of inheritance {item.get('mode_of_inheritance')!r} has no HPO term")
    if moi is not None and moi.upper() not in MOI_TERMS:
        raise ValueError(f"unknown MOI {moi!r}")
    adopted = _adopted(item["adoption"]) if item.get("adoption") else None
    # Our own curation of an entity ClinGen also curated: ClinGen is cited, ours stands
    reference = _adopted(item["clingen_reference"]) if item.get("clingen_reference") else None
    if item.get("evidence") is None:
        dropped.append("evidence (null: export with a kidney-genetics member's token)")
    evidence = _shaped(item.get("evidence") or {}, dict, "")
    methodology = item.get("methodology") or {}
    scores = {
        "genetic": item.get("genetic_score"),
        "experimental": item.get("experimental_score"),
        "total": item.get("total_score"),
    }
    if relationship == "susceptibility":  # GC scores its association section, not genetic
        scores["association"] = item.get("association_score")
        if scores["association"] is None:  # exports before GC #619 carry it in the trace only
            scores["association"] = (item.get("scores") or {}).get("association_total")
    summary = public_text(evidence.get("evidence_summary") or None, "evidence_summary", dropped)
    computed = item.get("computed_verdict")
    rationale = public_text(
        item.get("curator_classification_rationale"), "classification_rationale", dropped
    )
    final = _key(item["final_classification"])
    departs = []  # what the final class departs from; the reason is stored apart from the synopsis
    if not adopted and rationale and _key(computed) != final:
        departs.append("point model")
    if reference and (relationship != "mendelian" or _key(reference["classification"]) != final):
        if not rationale:
            raise ValueError(
                f"differs from ClinGen ({reference['classification']}) without a written reason"
            )
        departs.append("ClinGen")
    fields: dict[str, Any] = {
        "gene_symbol": item["approved_symbol"],
        "disease_id": (item.get("mondo_id") or "").replace("_", ":", 1),  # GC keeps MONDO_ as typed
        "disease_name": item.get("disease_name") or "",
        "relationship_type": relationship,
        "risk_allele": item.get("risk_allele") or None,  # GC #614: the named allele
        "evidence_strength": strength,
        "moi": moi.upper() if moi else None,
        # An adoption has no points and no GC methodology of its own: ClinGen's stands
        "methodology": ADOPTED if adopted else methodology.get("schema_name") or None,
        "methodology_version": (
            str(methodology["version"])
            if not adopted and methodology.get("version") is not None
            else None
        ),
        "source": SOURCE,
        "external_id": _curation_id(item),
        "external_url": item["url"],
        "external_curator": item.get("curator_name") or None,
        "ai_agents": _ai_agents(item),
        "external_reviewer": item.get("reviewer_name") or None,
        "scores": scores if not adopted and any(v is not None for v in scores.values()) else None,
        "diagnostics": _diagnostics(evidence, dropped),
        "evidence_data": _evidence_data(item, evidence, dropped),
        "clinical_group": _clinical_group(evidence, dropped),
        "citations": item.get("pmids") or [],
        "evidence_summary": summary,
        "classification_rationale": rationale if departs else None,
        "adopted_clingen": adopted or reference,
    }
    try:
        payload = AssociationCreate(**fields)
    except PydanticValidationError as e:
        reasons = _reasons(e)
        if fields["diagnostics"] is None or not all(r.startswith("diagnostics") for r in reasons):
            raise ValueError("; ".join(reasons)) from e
        # GC does not check evidence-table cells; diagnostics never score, so keep the
        # reviewed classification and report the diagnostics as dropped
        dropped.append(f"diagnostics ({'; '.join(reasons)})")
        try:
            payload = AssociationCreate(**{**fields, "diagnostics": None})
        except PydanticValidationError as e2:
            raise ValueError("; ".join(_reasons(e2))) from e2
    return payload.model_dump(mode="json", exclude={"gene_symbol"})


def _adopted(statement: Any) -> dict[str, Any]:
    """GC's ClinGen statement (VA-Spec, export `adoption` or `clingen_reference`) -> adopted_clingen."""
    try:
        panel = next(
            c for c in statement["contributions"] if c["activityType"]["name"] == "interpreter"
        )
        return {
            "id": statement["id"],
            "classification": statement["classification"],
            "expert_panel": panel["contributor"]["name"],
            "classified_date": str(panel.get("date") or "")[:10] or None,
            "url": statement["reportedIn"][0]["urls"][0],
        }
    except (KeyError, IndexError, TypeError, StopIteration) as e:
        raise ValueError(f"adoption statement is malformed ({e!r})") from e


def _ai_agents(item: dict[str, Any]) -> list[str] | None:
    """Software agents GC credits for curating or writing evidence rows (VA-Spec contributions);
    an approving agent is the reviewer (approval_kind), not a curation author."""
    names = {
        c["contributor"]["name"]
        for c in item.get("contributions") or []
        if c.get("contributor", {}).get("agentType") == "software"
        and c["contributor"].get("name")
        and c.get("activityType", {}).get("name") not in ("assessor", "approver")
    }
    return sorted(names) or None


def _approval(item: dict[str, Any]) -> dict[str, Any]:
    """Who approved the curation in Gene Curator (#639); exports without it are human-approved."""
    # ponytail: field names not final in GC #639; swap here once its export schema pins them
    if item.get("approval_kind") == "ai":
        return {"kind": "ai", "model": item.get("approval_model") or None}
    return {"kind": "human", "model": None}


def _reasons(e: PydanticValidationError) -> list[str]:
    return [f"{'.'.join(map(str, err['loc']))}: {err['msg']}" for err in e.errors()]


def _curation_id(item: dict[str, Any]) -> str:
    return str(UUID(item["curation_id"]))  # one spelling for storage and lookup


def _entries(
    evidence: dict[str, Any],
    key: str,
    model: type[BaseModel],
    texts: tuple[str, ...],
    dropped: list[str],
) -> list[dict[str, Any]]:
    """Each listed source or entity is checked on its own: a malformed one is dropped and
    reported, never fatal to the assessment."""
    out = []
    for i, entry in enumerate(_shaped(evidence.get(key) or [], list, f".{key}")):
        path = f"{key}[{i}]"
        if not isinstance(entry, dict):
            dropped.append(f"{path} (not an object)")
            continue
        entry = _known(model, _clean(entry), f"{key}[]", dropped)
        if isinstance(entry.get("record_ids"), str):  # GC exports a "; "-separated string
            entry["record_ids"] = [
                r.strip() for r in re.split(r"[;,]", entry["record_ids"]) if r.strip()
            ]
        for field in texts:
            entry[field] = public_text(entry.get(field), f"{path}.{field}", dropped)
        if entry.get("mondo_id"):
            entry["mondo_id"] = entry["mondo_id"].replace("_", ":", 1)  # GC keeps MONDO_ as typed
        try:
            out.append(model(**entry).model_dump(exclude_none=True))
        except PydanticValidationError as e:
            dropped.append(f"{path} ({'; '.join(_reasons(e))})")
    return out


def _assessment_values(item: dict[str, Any], dropped: list[str]) -> dict[str, Any]:
    """Map a no_association export row to the assessment; ValueError when KGDB cannot hold it."""
    if item["scope_name"] != SCOPE:
        raise ValueError(f"scope {item['scope_name']!r} is not {SCOPE!r}")
    if _key(item.get("final_classification")) != NO_ASSOCIATION_CLASS:
        raise ValueError(
            f"classification {item.get('final_classification')!r} is not {NO_ASSOCIATION_CLASS!r}"
        )
    if item.get("evidence") is None:
        raise ValueError("evidence is null: export with a kidney-genetics member's token")
    evidence = _shaped(item["evidence"], dict, "")
    rationale = public_text(evidence.get("rationale") or None, "rationale", dropped)
    if not rationale:
        raise ValueError("no rationale: the assessment must say why there is no association")
    methodology = item.get("methodology") or {}
    approval = _approval(item)
    return {
        "rationale": rationale,
        "evidence_summary": public_text(
            evidence.get("evidence_summary") or None, "evidence_summary", dropped
        ),
        "sources_checked": _entries(
            evidence, "sources_checked", SourceChecked, ("finding", "evidence_quote"), dropped
        ),
        "non_kidney_entities": _entries(
            evidence,
            "non_kidney_entities",
            NonKidneyEntity,
            ("note", "kidney_phenotype_via"),
            dropped,
        ),
        "methodology": methodology.get("schema_name") or None,
        "methodology_version": (
            str(methodology["version"]) if methodology.get("version") is not None else None
        ),
        "external_url": item["url"],
        "external_curator": item.get("curator_name") or None,
        "external_reviewer": item.get("reviewer_name") or None,
        "ai_agents": _ai_agents(item),
        "approval_kind": approval["kind"],
        "approval_model": approval["model"],
        "approved_at": (
            datetime.fromisoformat(item["approved_at"]) if item.get("approved_at") else None
        ),
    }


def _import_assessment(db: Session, item: dict[str, Any], report: dict[str, Any]) -> None:
    """Create, refresh or archive a gene's "no primary kidney association" assessment (#535)."""
    ref = {
        "curation_id": _curation_id(item),
        "gene_symbol": item["approved_symbol"],
        "hgnc_id": item["hgnc_id"],
        "entity_key": item["entity_key"],
    }
    row = db.query(Assessment).filter_by(external_id=ref["curation_id"]).first()
    # Gene Curator never reactivates an archived curation, so an archived row stays archived
    if row is not None and row.status == "archived":
        report["already_imported"].append(ref)
        return
    if item["status"] != "active":  # deleted, re-curated, or a real association won in GC
        if row is None:
            reason = f"curation is {item['status']} in Gene Curator ({item.get('archive_reason')})"
            report["rejected"].append({**ref, "reason": reason})
            return
        row.status = "archived"
        db.commit()
        report["no_association_archived"].append(ref)
        return
    gene = db.query(Gene).filter(Gene.hgnc_id == item["hgnc_id"]).first()
    if gene is None:
        report["genes_not_in_kgdb"].append(ref)
        return
    dropped: list[str] = []
    try:
        values = _assessment_values(item, dropped)
    except (ValueError, TypeError, AttributeError) as e:
        report["rejected"].append({**ref, "reason": str(e)})
        return
    if dropped:
        report["dropped_fields"].append({**ref, "fields": sorted(set(dropped))})
    # A curated association of the gene takes precedence over the assessment
    association = db.query(GDA).filter(GDA.gene_id == gene.id).order_by(GDA.id).first()
    if association is not None:
        report["conflicts"].append(
            {
                **ref,
                "reason": "the gene has a curated association, which takes precedence over "
                "a no-association assessment",
                "existing_record_id": association.id,
                "existing_source": association.source,
                "existing_status": association.status,
            }
        )
        return
    if row is not None and all(getattr(row, k) == v for k, v in values.items()):
        report["already_imported"].append(ref)
        return
    current = db.query(Assessment).filter_by(gene_id=gene.id, status="active").first()
    replaced = row is not None or current is not None
    if current is not None and current is not row:  # a newer Gene Curator assessment
        current.status = "archived"
        db.flush()  # one active assessment per gene (uq_gnaa_active_gene)
    if row is None:
        row = Assessment(gene_id=gene.id, external_id=ref["curation_id"], status="active")
        db.add(row)
    for key, value in values.items():
        setattr(row, key, value)
    try:
        db.commit()
    except (IntegrityError, DataError) as e:  # a concurrent upload, or a check the code lacks
        db.rollback()
        report["rejected"].append({**ref, "reason": str(e.orig)})
        return
    report["no_association_replaced" if replaced else "no_association_created"].append(ref)


def _commit_row(
    db: Session,
    record: GDA,
    event_type: str,
    admin: User,
    ref: dict[str, Any],
    report: dict[str, Any],
) -> bool:
    """Commit an imported or replaced row; record conflicts/DB errors without aborting the batch."""
    try:
        _commit_unique(db, record, event_type, admin)
    except ResourceConflictError as e:  # a concurrent upload took the key
        report["conflicts"].append({**ref, "reason": e.message})
        return False
    except (IntegrityError, DataError) as e:  # a database check the schema does not mirror
        db.rollback()
        report["rejected"].append({**ref, "reason": str(e.orig)})
        return False
    return True


def _import_row(
    db: Session, item: dict[str, Any], author: User, admin: User, report: dict[str, Any]
) -> None:
    ref = {
        "curation_id": _curation_id(item),
        "gene_symbol": item["approved_symbol"],
        "hgnc_id": item["hgnc_id"],
        "entity_key": item["entity_key"],
    }
    done = db.query(GDA).filter_by(source=SOURCE, external_id=ref["curation_id"]).first()
    if done:
        _refresh(db, done, item, ref, admin, report)
        return
    # An older curation replaced by a newer import must not come back from an old file
    replaced = (
        db.query(Event.association_id)
        .filter(Event.snapshot["source"].astext == SOURCE)
        .filter(Event.snapshot["external_id"].astext == ref["curation_id"])
        .first()
    )
    if replaced:
        report["already_imported"].append({**ref, "record_id": replaced[0], "replaced": True})
        return
    gene = db.query(Gene).filter(Gene.hgnc_id == item["hgnc_id"]).first()
    if gene is None:
        report["genes_not_in_kgdb"].append(ref)
        return
    dropped: list[str] = []
    try:
        values = _values(item, dropped)
    except (ValueError, TypeError, AttributeError) as e:
        report["rejected"].append({**ref, "reason": str(e)})
        return
    if dropped:
        report["dropped_fields"].append({**ref, "fields": sorted(set(dropped))})
    # The unique key: gene + disease + MOI + relationship type + risk allele (uq_gda_entity)
    existing = same_entity(db.query(GDA), SimpleNamespace(gene_id=gene.id, **values)).first()
    approval = _approval(item)
    this_upload = {
        r["record_id"] for key in ("created", "replaced", "metadata_updated") for r in report[key]
    }
    if existing is not None:  # a decision made since the read counts (see _refresh)
        db.refresh(existing, with_for_update=True)
    if (
        existing is not None
        and existing.source == SOURCE
        and existing.curator_id == author.id  # not taken over and edited by a KGDB curator
        and existing.id not in this_upload
    ):
        # A Gene Curator re-curation replaces its earlier import; the event trace keeps the old one.
        # Two curations of one entity in the same file stay a conflict.
        _reimport(db, existing, item, values, author, ref, admin, report)
        return
    if existing is not None:
        db.commit()  # release the lock
        report["conflicts"].append(
            {
                **ref,
                "reason": "a KGDB record already exists for this gene, disease, MOI and "
                "relationship type; compare them",
                "existing_record_id": existing.id,
                "existing_source": existing.source,
                "existing_status": existing.status,
            }
        )
        return
    # AI-approved rows are published at once, pending a KGDB human review (#639)
    published = {"status": "published", "published_at": datetime.now(UTC)}
    record = GDA(
        gene_id=gene.id,
        curator_id=author.id,
        **(published if approval["kind"] == "ai" else {"status": "draft"}),
        approval_kind=approval["kind"],
        approval_model=approval["model"],
        **values,
    )
    db.add(record)
    if _commit_row(db, record, IMPORT, admin, ref, report):  # event by the admin who uploaded
        report["created"].append({**ref, "record_id": record.id})


def _replace(record: GDA, values: dict[str, Any], approval: dict[str, Any], author: User) -> None:
    """Overwrite an imported record with its re-curation: GC's review starts over in KGDB too."""
    for key, value in values.items():
        setattr(record, key, value)
    ai = approval["kind"] == "ai"
    record.status = "published" if ai else "draft"
    record.published_at = datetime.now(UTC) if ai else None
    record.approval_kind, record.approval_model = approval["kind"], approval["model"]
    record.curator_id = author.id
    record.reviewer_id = record.submitted_at = record.reviewed_at = None
    restart_review(record)


def _sign_off(record: GDA) -> dict[str, Any] | None:
    """The human approval a replacement takes away, for the import report."""
    if record.human_reviewed_at is not None:
        user_id, at, kind = record.human_reviewer_id, record.human_reviewed_at, "human_review"
    elif record.status == "published" and record.reviewer_id is not None:
        user_id, at, kind = record.reviewer_id, record.reviewed_at, "publication"
    else:
        return None
    return {
        "sign_off": kind,
        "signed_off_by": user_id,
        "signed_off_at": at.isoformat() if at else None,
    }


def _keep_version(record: GDA, values: dict[str, Any]) -> dict[str, Any]:
    """A version missing from the export is not a change while the methodology is the same."""
    if values["methodology_version"] is None and values["methodology"] == record.methodology:
        return {**values, "methodology_version": record.methodology_version}
    return values


def _loses_evidence(record: GDA, item: dict[str, Any], values: dict[str, Any]) -> bool:
    """An export without evidence would erase something the record holds."""
    if item.get("evidence") is not None:
        return False
    fields = ("evidence_summary", "diagnostics", "clinical_group")
    if any(getattr(record, f) and not values[f] for f in fields):
        return True
    return bool(set(record.evidence_data or {}) - set(values["evidence_data"] or {}))


def _changes(record: GDA, item: dict[str, Any], values: dict[str, Any]) -> set[str]:
    """The fields in which an export row says something else than the record."""
    approval = _approval(item)
    same_kind = approval["kind"] == (record.approval_kind or "human")
    if same_kind:
        values = {**values, "approval_model": approval["model"]}
    changed = changed_fields(record, _keep_version(record, values))
    # Who approved it over there no longer matters once a person decided about it here: signed
    # it off, sent it back (reviewer_id stays) or objected to it
    decided = (
        _sign_off(record) is not None
        or record.reviewer_id is not None
        or record.review_state in ("changes_requested", "under_discussion")
    )
    if not same_kind and not decided:
        changed.add("approval_kind")
    return changed


def _reimport(
    db: Session,
    record: GDA,
    item: dict[str, Any],
    values: dict[str, Any],
    author: User,
    ref: dict[str, Any],
    admin: User,
    report: dict[str, Any],
) -> None:
    """Update a locked record from a changed export row. Only a change in reviewed content (or an
    AI approval that became human, or the reverse) starts its review over."""
    if _loses_evidence(record, item, values):
        db.commit()  # release the lock
        reason = (
            "evidence is null: export with a kidney-genetics member's token; "
            "the record in KGDB was kept as it is"
        )
        report["rejected"].append({**ref, "record_id": record.id, "reason": reason})
        return
    values = _keep_version(record, values)
    approval = _approval(item)
    changed = _changes(record, item, values)
    ref = {**ref, "record_id": record.id, "changed_fields": sorted(changed)}
    if changed <= BOOKKEEPING_FIELDS:
        for key in changed:
            setattr(record, key, approval["model"] if key == "approval_model" else values[key])
        if _commit_row(db, record, METADATA, admin, ref, report):
            report["metadata_updated"].append(ref)
        return
    signed = _sign_off(record)
    _replace(record, values, approval, author)
    if _commit_row(db, record, REPLACE, admin, ref, report):
        report["replaced"].append(ref)
        if signed:
            report["sign_offs_reset"].append({**ref, **signed})


def _refresh(
    db: Session,
    record: GDA,
    item: dict[str, Any],
    ref: dict[str, Any],
    admin: User,
    report: dict[str, Any],
) -> None:
    """An already imported curation: replace the record if Gene Curator changed it since."""
    dropped: list[str] = []
    try:
        values = _values(item, dropped)
    except (ValueError, TypeError, AttributeError):
        values = None  # an unimportable re-export never overwrites what KGDB holds
    author = import_account(db)
    if values is not None and _outdated(record, item, values, author):
        # Lock and look again: a reviewer may have signed off, or a curator taken the record
        # over, since it was read
        db.refresh(record, with_for_update=True)
        if _outdated(record, item, values, author):
            _reimport(db, record, item, values, author, ref, admin, report)
            return
        db.commit()  # release the lock
    report["already_imported"].append({**ref, "record_id": record.id})


def _outdated(record: GDA, item: dict[str, Any], values: dict[str, Any], author: User) -> bool:
    """Gene Curator changed the record, and no KGDB curator took it over (that keeps their edits)."""
    return record.curator_id == author.id and bool(_changes(record, item, values))


def import_export(db: Session, items: list[dict[str, Any]], admin: User) -> dict[str, Any]:
    """Create a draft (published if AI-approved) per export row, or replace the earlier import of
    a re-curated entity; records not from Gene Curator are never changed."""
    report: dict[str, Any] = {
        "rows": len(items),
        "created": [],
        "already_imported": [],
        "replaced": [],
        "metadata_updated": [],  # only credit or links changed; review state kept
        "sign_offs_reset": [],  # replaced records that lose a human approval (also in replaced)
        "conflicts": [],
        "rejected": [],
        "genes_not_in_kgdb": [],
        "dropped_fields": [],
        "no_association_created": [],
        "no_association_replaced": [],
        "no_association_archived": [],
    }
    author = import_account(db)
    for item in {_curation_id(i): i for i in items}.values():  # pages may overlap
        if item.get("relationship_type") == NO_ASSOCIATION:
            _import_assessment(db, item, report)
        else:
            _import_row(db, item, author, admin, report)
    logger.sync_info(
        "Gene Curator import finished",
        rows=len(items),
        **{k: len(v) for k, v in report.items() if isinstance(v, list)},
    )
    return report

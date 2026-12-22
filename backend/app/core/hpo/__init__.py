"""
HPO (Human Phenotype Ontology) API client modules.

This package provides a modular, extensible architecture for interacting with
the HPO API: term hierarchy traversal and gene-disease-phenotype annotations.
"""

from app.core.hpo.annotations import HPOAnnotations
from app.core.hpo.base import HPOAPIBase
from app.core.hpo.models import (
    Disease,
    Gene,
    HPOTerm,
    TermAnnotations,
)
from app.core.hpo.terms import HPOTerms

__all__ = [
    # Base classes
    "HPOAPIBase",
    # API modules
    "HPOTerms",
    "HPOAnnotations",
    # Models
    "HPOTerm",
    "Gene",
    "Disease",
    "TermAnnotations",
]

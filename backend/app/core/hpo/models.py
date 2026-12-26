"""
Pydantic models for HPO API responses and data structures.
"""

from pydantic import BaseModel, Field


class HPOTerm(BaseModel):
    """HPO term model."""

    id: str
    name: str
    definition: str | None = None
    synonyms: list[str] = Field(default_factory=list)
    is_obsolete: bool = False
    replaced_by: str | None = None
    children: list[str] = Field(default_factory=list)
    parents: list[str] = Field(default_factory=list)


class Gene(BaseModel):
    """Gene model from HPO."""

    id: str  # NCBIGene:XXXXX
    name: str  # Gene symbol

    @property
    def symbol(self) -> str:
        """Get gene symbol (alias for name)."""
        return self.name

    @property
    def entrez_id(self) -> int | None:
        """Extract numeric Entrez ID from NCBIGene identifier."""
        if self.id and self.id.startswith("NCBIGene:"):
            try:
                return int(self.id.split(":")[1])
            except (ValueError, IndexError):
                pass
        return None


class Disease(BaseModel):
    """Disease model from HPO."""

    id: str  # Disease ID (e.g., OMIM:XXXXX, ORPHA:XXXXX) from HPO API
    name: str
    mondoId: str | None = Field(None, alias="mondoId")
    description: str | None = None

    class Config:
        populate_by_name = True


class TermAnnotations(BaseModel):
    """Annotations for an HPO term."""

    genes: list[Gene] = Field(default_factory=list)
    diseases: list[Disease] = Field(default_factory=list)
    assays: list[dict] = Field(default_factory=list)
    medicalActions: list[dict] = Field(default_factory=list, alias="medicalActions")

    class Config:
        populate_by_name = True

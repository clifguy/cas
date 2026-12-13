"""Resolve a vault vocabulary at write time. Rows retain their own policies."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from sage.models.enums import EdgeType, ResolutionPolicy


class AuxiliaryEdge(BaseModel):
    """A directional relationship declared by one vault."""

    model_config = ConfigDict(extra="forbid")
    edge_type: str = Field(
        description="Vault-local relationship name.", pattern="^[a-z][a-z0-9_]{0,63}$"
    )
    description: str = Field(description="Meaning from source to target.", pattern=r"\S")
    resolution_policy: Literal[
        "none", "transitive_source", "transitive_target", "transitive_both"
    ] = Field(description="Policy for newly created edges.")
    writable: bool = Field(
        default=True, strict=True, description="Whether new relationships of this type are allowed."
    )


class AuxiliaryRegistry(BaseModel):
    model_config = ConfigDict(extra="forbid")
    entries: list[AuxiliaryEdge] = Field(description="Vault declarations, including retired names.")

    @model_validator(mode="after")
    def _validate_names(self) -> "AuxiliaryRegistry":
        validate_declarations(self.entries)
        return self


_DEFAULT_POLICIES: dict[EdgeType, ResolutionPolicy] = {
    EdgeType.SUPERSEDES: ResolutionPolicy.NONE,
    EdgeType.RETRACTS: ResolutionPolicy.NONE,
    EdgeType.MERGED_FROM: ResolutionPolicy.NONE,
    EdgeType.DERIVED_FROM: ResolutionPolicy.TRANSITIVE_SOURCE,
    EdgeType.INSTANTIATED_FROM: ResolutionPolicy.TRANSITIVE_BOTH,
    EdgeType.REFERENCES: ResolutionPolicy.TRANSITIVE_BOTH,
    EdgeType.COVERS: ResolutionPolicy.TRANSITIVE_BOTH,
    EdgeType.BUNDLES_WITH: ResolutionPolicy.TRANSITIVE_BOTH,
    EdgeType.DEPENDS_ON: ResolutionPolicy.TRANSITIVE_BOTH,
    EdgeType.AUTHORITATIVE_FOR: ResolutionPolicy.TBD,
    EdgeType.SYNC_TARGET: ResolutionPolicy.TBD,
}


_DESCRIPTIONS = {
    "supersedes": "Source immediately replaces target.",
    "retracts": "Source disclaims the identified edge from its source anchor forward.",
    "merged_from": "Source chain absorbs the target chain.",
    "references": "Source refers to target.",
    "depends_on": "Source requires target to satisfy the vault dependency rules.",
    "derived_from": "Source derives from a specific target version.",
    "covers": "Source addresses the scope or requirements of target.",
    "bundles_with": "Source belongs with target as part of a set.",
    "instantiated_from": "Source is an instance of the target template.",
    "authoritative_for": "Reserved. No settled direction or policy.",
    "sync_target": "Reserved. No settled direction or policy.",
}
OPTIONAL = {"covers", "bundles_with", "instantiated_from"}


def validate_declarations(entries: list[AuxiliaryEdge]) -> None:
    names = set()
    for entry in entries:
        name = entry.edge_type
        if name in names:
            raise ValueError(f"Duplicate edge type {name!r}")
        names.add(name)
        if name in _DEFAULT_POLICIES and name not in OPTIONAL:
            raise ValueError(f"Standard or reserved edge type {name!r} cannot be declared")


class EdgeTypeRegistry:
    def __init__(self, policies: dict[EdgeType, ResolutionPolicy]) -> None:
        self._policies: dict[str, ResolutionPolicy] = {str(k): v for k, v in policies.items()}
        self._entries: dict[str, AuxiliaryEdge] = {}

    @classmethod
    def default(cls) -> EdgeTypeRegistry:
        return cls(_DEFAULT_POLICIES)

    @classmethod
    def from_entries(cls, entries: list[AuxiliaryEdge]) -> EdgeTypeRegistry:
        result = cls.default()
        for entry in entries:
            result._entries[entry.edge_type] = entry
            result._policies[entry.edge_type] = ResolutionPolicy(entry.resolution_policy)
        return result

    def known(self, name: str) -> bool:
        return name in self._policies

    def auxiliary(self, name: str) -> bool:
        return name in self._entries

    def variable_policy_names(self) -> frozenset[str]:
        """Include optional names even after fallback to the legacy vocabulary.

        A stored edge can carry a former local policy regardless of the
        name's current origin, write availability or default policy.
        """
        return frozenset(self._entries) | OPTIONAL

    def entries(self) -> list[dict]:
        entries = []
        for name, policy in self._policies.items():
            declaration = self._entries.get(name)
            origin = "legacy" if name in OPTIONAL or policy == ResolutionPolicy.TBD else "standard"
            entries.append(
                dict(
                    edge_type=name,
                    origin="auxiliary" if declaration else origin,
                    description=declaration.description if declaration else _DESCRIPTIONS[name],
                    resolution_policy=policy.value,
                    writable=declaration.writable
                    if declaration
                    else policy != ResolutionPolicy.TBD,
                )
            )
        return entries

    def retired(self, name: str) -> bool:
        entry = self._entries.get(name)
        return entry is not None and not entry.writable

    def policy_for(self, edge_type: str) -> ResolutionPolicy:
        return self._policies[edge_type]

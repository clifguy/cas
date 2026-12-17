"""Edge-type resolution-policy registry (CAS-ADR-017).

Each vault has a registry assigning a ResolutionPolicy to every edge type
the vault uses. The policy is consulted at edge creation time (write-time
invariant enforcement) and frozen onto the edge row; later registry edits
do not retroactively change resolution behavior for existing edges.

The built-in policies are used to initialize vault definitions and by
legacy conversion. Running vaults load their definitions from PostgreSQL
(CAS-ADR-063).
"""

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from sage.models.enums import EdgeType, ResolutionPolicy
from sage.models.schemas import EdgeDefinition, _JsonbTextStr

_DEFAULT_POLICIES: dict[str, ResolutionPolicy] = {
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


_RESERVED_DESCRIPTION = (
    "Reserved name. No direction or resolution policy is settled, "
    "and no edge of this type can be created."
)

_BUILTIN_DESCRIPTIONS = (
    (
        "standard",
        {
            EdgeType.DEPENDS_ON: (
                "The source requires the target to satisfy the vault's dependency rules."
            ),
            EdgeType.DERIVED_FROM: "The source derives from a specific version of the target.",
            EdgeType.MERGED_FROM: "The source chain absorbs the target chain.",
            EdgeType.REFERENCES: "The source refers to the target.",
            EdgeType.RETRACTS: (
                "The source chain disclaims the edge named by retracted_edge_id, "
                "from the anchored source version forward. A retraction has no target document."
            ),
            EdgeType.SUPERSEDES: "The source version immediately replaces the target version.",
        },
    ),
    (
        "auxiliary",
        {
            EdgeType.BUNDLES_WITH: "The source belongs with the target as part of a set.",
            EdgeType.COVERS: "The source addresses the scope or requirements of the target.",
            EdgeType.INSTANTIATED_FROM: (
                "The source is an instance of the target template, "
                "whose later revisions remain relevant."
            ),
        },
    ),
    (
        "reserved",
        {
            EdgeType.AUTHORITATIVE_FOR: _RESERVED_DESCRIPTION,
            EdgeType.SYNC_TARGET: _RESERVED_DESCRIPTION,
        },
    ),
)


AuxiliaryEdgeName = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")]


class AuxiliaryEdge(BaseModel):
    """A directional relationship declared by one vault."""

    model_config = ConfigDict(extra="forbid")

    edge_type: AuxiliaryEdgeName = Field(description="Vault-local relationship name.")
    description: _JsonbTextStr = Field(
        description="Nonblank meaning from source to target, with no NUL characters.",
        pattern=r"\S",
    )
    resolution_policy: Literal[
        "none", "transitive_source", "transitive_target", "transitive_both"
    ] = Field(description="Resolution policy of this type.")
    writable: bool = Field(
        default=True, strict=True, description="Whether new relationships of this type are allowed."
    )


class AuxiliaryRegistry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    entries: list[AuxiliaryEdge] = Field(description="Vault declarations, including retired names.")

    @model_validator(mode="after")
    def _validate_names(self) -> "AuxiliaryRegistry":
        names: set[str] = set()
        for entry in self.entries:
            if entry.edge_type in names:
                raise ValueError(f"Duplicate edge type {entry.edge_type!r}")
            names.add(entry.edge_type)
        return self

    @classmethod
    def from_definitions(cls, definitions: Iterable[EdgeDefinition]) -> "AuxiliaryRegistry":
        entries = [
            AuxiliaryEdge.model_construct(
                edge_type=item.edge_type,
                description=item.description,
                resolution_policy=item.resolution_policy.value,
                writable=item.writable,
            )
            for item in definitions
            if item.origin == "auxiliary"
        ]
        return cls(entries=sorted(entries, key=lambda item: item.edge_type))

    def definitions(self) -> list[EdgeDefinition]:
        return [
            EdgeDefinition(
                edge_type=item.edge_type,
                description=item.description,
                resolution_policy=ResolutionPolicy(item.resolution_policy),
                writable=item.writable,
                origin="auxiliary",
            )
            for item in sorted(self.entries, key=lambda item: item.edge_type)
        ]


@dataclass(frozen=True)
class AuxiliaryDefinitionChange:
    name: str
    current: EdgeDefinition | None
    requested: EdgeDefinition | None

    @property
    def removes_row(self) -> bool:
        return self.current is not None and (
            self.requested is None
            or self.current.resolution_policy != self.requested.resolution_policy
        )


class EdgeTypeRegistry:
    def __init__(self, policies: dict[str, ResolutionPolicy]) -> None:
        self._policies = dict(policies)
        self._definitions = {entry.edge_type: entry for entry in self.entries()}

    @classmethod
    def default(cls) -> "EdgeTypeRegistry":
        return cls(_DEFAULT_POLICIES)

    @classmethod
    def from_definitions(cls, definitions: Iterable[EdgeDefinition]) -> "EdgeTypeRegistry":
        registry = cls.default()
        registry._definitions = {entry.edge_type: entry for entry in definitions}
        return registry

    def auxiliary_section(self) -> AuxiliaryRegistry:
        return AuxiliaryRegistry.from_definitions(self._definitions.values())

    def definition_for(self, edge_type: str) -> EdgeDefinition | None:
        return self._definitions.get(edge_type)

    def auxiliary_names(self) -> frozenset[str]:
        return frozenset(
            name
            for name, definition in self._definitions.items()
            if definition.origin == "auxiliary"
        )

    def entries(self) -> list[EdgeDefinition]:
        entries: list[EdgeDefinition] = []
        for origin, descriptions in _BUILTIN_DESCRIPTIONS:
            for edge_type in sorted(descriptions):
                if edge_type in self._policies:
                    policy = self._policies[edge_type]
                    entries.append(
                        EdgeDefinition(
                            edge_type=edge_type,
                            description=descriptions[edge_type],
                            origin=origin,
                            resolution_policy=policy,
                            writable=policy != ResolutionPolicy.TBD,
                        )
                    )
        return entries

    def policy_for(self, edge_type: str) -> ResolutionPolicy:
        definition = self.definition_for(edge_type)
        if definition is not None:
            return definition.resolution_policy
        try:
            return self._policies[edge_type]
        except KeyError as e:
            raise KeyError(f"No resolution_policy registered for edge_type {edge_type!r}") from e

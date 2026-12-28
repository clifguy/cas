"""Which documents a search ranks last: the displaced ones (CAS-ADR-062).

Lives in the models leaf so the content-store port can accept the value and the
vault configuration can derive it without either importing the other.
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class Displacement:
    """The lifecycle states that mean a document has been displaced, per doc_type.

    ``states`` displace a document of any doc_type, or of none. ``scoped`` pairs
    a doc_type with a state that displaces that doc_type alone, because a vault
    may scope a supersession to some doc_types (CAS-ADR-054) while others rest
    in the same state in good standing. The default displaces nothing.
    """

    states: frozenset[str] = frozenset()
    scoped: frozenset[tuple[str, str]] = frozenset()

    def covers(self, doc_type: str | None, lifecycle_status: str | None) -> bool:
        """Whether a document of ``doc_type`` in ``lifecycle_status`` is displaced."""
        return lifecycle_status in self.states or (doc_type, lifecycle_status) in self.scoped

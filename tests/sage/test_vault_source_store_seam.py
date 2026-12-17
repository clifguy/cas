"""VaultSourceStore adapter-seam contract: ABC, filesystem binding, stub.

Proves the vault-source store is a real swappable port (CAS-ADR-043): a
``VaultSourceStore`` ABC, a concrete ``FilesystemVaultSourceStore``, and a
``DocumentStoreVaultSourceStore`` stub that fully implements the port surface
(every method present, raising until the cloud adapter lands). The structural
tests (T1-T5) guard that surface so a method added to the port cannot be
silently omitted from a binding, and a signature on the source-byte half cannot
drift between the port and either binding.

The dispatch / substitutability behavior (env override vs config key) is covered
by tests/sage/test_vault_source_binding.py (VSB-001/002); this module is the
structural mirror of tests/sage/test_graph_store_seam.py.
"""

from __future__ import annotations

import functools
import inspect
from pathlib import Path

import pytest

from sage.config import StackDocumentStoreConfig
from sage.services.vault_source_errors import (
    SOURCE_BYTE_METHOD_NAMES,
    _TranslatingVaultSourceStore,
)
from sage.vault_source_binding import (
    DocumentStoreVaultSourceStore,
    FilesystemVaultSourceStore,
    SupportsSourceDownloadUrl,
    VaultSourceStore,
)
from tests.helpers.seam_signatures import (
    assert_signature_conforms,
    parametrized_values,
    port_surface,
    public_members,
)

# Methods whose concrete return type legitimately narrows the port's, sanctioned
# by CAS-ADR-043 ("richer-binding capabilities live inside the binding"): the
# filesystem binding always has a config path, so it returns ``Path`` where the
# port returns ``Path | None``. For these, parameter parity is asserted but the
# return annotation is exempt. Keyed by (binding, method).
_RETURN_NARROWED = {(FilesystemVaultSourceStore, "config_locator")}

# The translating wrapper is a binding by the same contract: it is what every
# caller that resolves the store actually holds, and it stands in front of both
# concrete bindings. Included here rather than tested separately because T4/T5
# are what make its coverage of the port structural -- a source-byte method
# added to the port that the wrapper does not install fails T4 by name, which
# is the property that let the hand-placement gate be deleted (CAS-ADR-043).
# Its download-URL variant is deliberately absent: T4 reads methods declared
# directly on a class, and that subclass declares only the capability method
# and inherits the port surface pinned here. Its capability scoping is pinned
# by tests/sage/test_vault_source_store_translation.py instead.
_BINDINGS = [
    FilesystemVaultSourceStore,
    DocumentStoreVaultSourceStore,
    _TranslatingVaultSourceStore,
]


# --------------------------------------------------------------------------- #
# Structural contract (T1-T5)
# --------------------------------------------------------------------------- #


def test_vss_t1_port_is_abstract():
    """T1: VaultSourceStore is a genuine ABC and cannot be instantiated.

    Trap: were it a plain class with no @abstractmethod members,
    ``VaultSourceStore()`` would succeed and the seam would be a port in name
    only."""
    assert inspect.isabstract(VaultSourceStore)
    assert len(VaultSourceStore.__abstractmethods__) > 0
    with pytest.raises(TypeError):
        VaultSourceStore()  # type: ignore[abstract]


def test_vss_t2_filesystem_binding_is_concrete():
    """T2: FilesystemVaultSourceStore implements the full port (no leftovers).

    Trap: a single un-implemented abstract method flips isabstract back to True
    and makes the class un-instantiable."""
    assert issubclass(FilesystemVaultSourceStore, VaultSourceStore)
    assert not inspect.isabstract(FilesystemVaultSourceStore)
    FilesystemVaultSourceStore(Path("/unused"))  # must not raise


def test_vss_t3_document_store_stub_is_concrete():
    """T3: DocumentStoreVaultSourceStore implements the full port and instantiates.

    Trap: a stub that silently omitted a method would stay abstract; the
    instantiation below would raise."""
    assert issubclass(DocumentStoreVaultSourceStore, VaultSourceStore)
    assert not inspect.isabstract(DocumentStoreVaultSourceStore)
    DocumentStoreVaultSourceStore(StackDocumentStoreConfig())  # must not raise


# Optional richer-binding capabilities (CAS-ADR-043 s5): capability protocols a
# binding MAY implement on top of the port. Their methods are a legitimate part of
# a binding's public surface but are deliberately absent from the port ABC, which
# stays satisfiable by its weakest binding. Keyed by binding class; the allowed
# method names are derived from the protocol so there is one source of truth.
_OPTIONAL_CAPABILITIES: dict[type, tuple[type, ...]] = {
    DocumentStoreVaultSourceStore: (SupportsSourceDownloadUrl,),
}

# Concrete port methods: non-abstract public methods the ABC defines with a
# default (lifecycle helpers such as ``close``). They are part of the sanctioned
# surface whether a binding inherits the default (absent from its direct methods)
# or overrides it (present) -- so the binding's surface is bounded above by the
# full sanctioned set, not required to equal it. Derived, so a new concrete port
# method joins automatically.
_CONCRETE_PORT_METHODS = public_members(VaultSourceStore) - set(
    VaultSourceStore.__abstractmethods__
)


@pytest.mark.parametrize("binding", _BINDINGS)
def test_vss_t4_binding_surface_matches_port(binding):
    """T4: each binding's public surface is the port's abstract set, plus any
    optional richer-binding capability protocol it implements (CAS-ADR-043 s5),
    plus any concrete port lifecycle method it may override.

    Trap: a binding-private public method that is NOT part of the port surface, a
    declared optional capability, or a concrete port method (drift) would fall
    outside ``allowed``; and a port method dropped from a binding would leave an
    abstract method unimplemented."""
    allowed = set(VaultSourceStore.__abstractmethods__) | _CONCRETE_PORT_METHODS
    for proto in _OPTIONAL_CAPABILITIES.get(binding, ()):
        allowed |= public_members(proto)
    surface = public_members(binding)
    # Drift guard: every public method the binding exposes is sanctioned.
    assert surface <= allowed, f"unsanctioned public methods: {sorted(surface - allowed)}"
    # Completeness: every abstract port method is implemented directly on the binding.
    assert set(VaultSourceStore.__abstractmethods__) <= surface


# The translating wrapper's source-byte half is generated: each delegate is a
# ``functools.wraps`` forwarder of the port's own method, taking ``*args,
# **kwargs`` and passing them to the wrapped binding. Its signature therefore
# reads as the port's, and comparing it would compare the port to itself, so
# these pairs are declared forwarders instead. Derived from the set the wrapper
# installs, so a source-byte method added to the port is declared here without
# an edit.
_FORWARDED = frozenset((_TranslatingVaultSourceStore, name) for name in SOURCE_BYTE_METHOD_NAMES)

# (binding, method) pairs whose signature is known to differ from the port's
# beyond the sanctioned return narrowing above. Deliberately empty; a pin whose
# drift is later fixed fails T5, so the set can only shrink.
KNOWN_SIGNATURE_DIVERGENCES: frozenset[tuple[type, str]] = frozenset()


@pytest.mark.parametrize("binding", _BINDINGS)
@pytest.mark.parametrize("method_name", sorted(port_surface(VaultSourceStore)))
def test_vss_t5_binding_signature_matches_port(binding, method_name):
    """T5: each binding method's signature matches the port's.

    Trap: a parameter rename, default change, or annotation drift on the
    source-byte half would break substitutability silently while T2-T4 stay
    green. The one sanctioned divergence (covariant return narrowing on
    ``config_locator``) is checked at parameter level only. Concrete port
    methods are included, so a binding's override of a lifecycle default such
    as ``close`` is compared; a binding that inherits the default conforms by
    identity rather than by comparing the port's function to itself, and the
    translating wrapper's generated source-byte delegates are checked as
    declared forwarders for the same reason."""
    assert_signature_conforms(
        VaultSourceStore,
        binding,
        method_name,
        return_narrowed=_RETURN_NARROWED,
        divergences=KNOWN_SIGNATURE_DIVERGENCES,
        forwarders=_FORWARDED,
    )


def test_vss_t5b_signature_gate_covers_every_port_method_on_every_binding():
    """T5b: T5 is parametrized over the whole port surface and every binding.

    Trap: a method list narrowed back to the abstract set leaves overrides of
    concrete port methods unchecked, and a bindings list that lost one leaves
    that binding free to drift. Both are read back from the collected
    parametrization, not restated."""
    assert _CONCRETE_PORT_METHODS  # precondition: the widening is not vacuous
    assert parametrized_values(test_vss_t5_binding_signature_matches_port, "binding") == _BINDINGS
    assert parametrized_values(test_vss_t5_binding_signature_matches_port, "method_name") == sorted(
        port_surface(VaultSourceStore)
    )


def test_vss_t5c_binding_signature_mutation_turns_the_gate_red(monkeypatch):
    """T5c: a deliberate drift on a real binding fails the gate it runs through.

    Two arms, one per door into a self-comparison. A concrete port method a
    binding overrides -- where the widened parametrization is live -- given a
    required keyword-only parameter. And a translating delegate replaced by a
    forwarder of the port's own method that narrows what it accepts, which the
    followed signature would report as conforming.
    """

    def drifted_close(self, *, drift_probe: int) -> None:
        return None

    monkeypatch.setattr(DocumentStoreVaultSourceStore, "close", drifted_close)
    with pytest.raises(AssertionError, match="DocumentStoreVaultSourceStore.close"):
        test_vss_t5_binding_signature_matches_port(DocumentStoreVaultSourceStore, "close")

    forwarded = sorted(SOURCE_BYTE_METHOD_NAMES)[0]
    port_method = getattr(VaultSourceStore, forwarded)

    @functools.wraps(port_method)
    def narrowed(self, vault_id):
        return None

    narrowed.__isabstractmethod__ = False
    monkeypatch.setattr(_TranslatingVaultSourceStore, forwarded, narrowed)
    with pytest.raises(AssertionError, match=f"_TranslatingVaultSourceStore.{forwarded}"):
        test_vss_t5_binding_signature_matches_port(_TranslatingVaultSourceStore, forwarded)


# --------------------------------------------------------------------------- #
# Behavioral contract (B1-)
#
# Obligations every binding must honor identically, asserted once against the
# port surface and parameterized over the concrete bindings, so a future
# binding inherits them for free. The structural tests above cannot see a
# method that exists on both bindings but behaves differently; this section
# exists to catch exactly that divergence.
# --------------------------------------------------------------------------- #

# A retired config section in the shape the migration warning targets
# (CAS-ADR-046). Its content is irrelevant to the warning -- presence of the
# key is the trigger -- but a realistic shape keeps the staged config honest.
_RETIRED_LEGACY_SECTION = {
    "adapters": [
        {
            "source_type": "docx",
            "enabled": True,
            "config": {"file_extensions": [".docx"]},
        },
    ],
}


def test_has_local_tree_is_true_for_filesystem_and_false_for_document_store(tmp_path, monkeypatch):
    local = FilesystemVaultSourceStore(tmp_path)
    remote = DocumentStoreVaultSourceStore(StackDocumentStoreConfig())

    def refuse_locator(*_args):
        raise AssertionError("local-tree capability consulted the config locator")

    monkeypatch.setattr(FilesystemVaultSourceStore, "config_locator", refuse_locator, raising=False)
    monkeypatch.setattr(
        DocumentStoreVaultSourceStore, "config_locator", refuse_locator, raising=False
    )

    assert isinstance(VaultSourceStore.has_local_tree, property)
    assert VaultSourceStore.has_local_tree.fset is None
    assert local.has_local_tree is True
    assert remote.has_local_tree is False
    assert _TranslatingVaultSourceStore(local).has_local_tree is True
    assert _TranslatingVaultSourceStore(remote).has_local_tree is False
    assert "has_local_tree" not in SOURCE_BYTE_METHOD_NAMES

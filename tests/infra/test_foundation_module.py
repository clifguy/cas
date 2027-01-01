"""Structural and security-posture gate for the foundation hosting module.

Locks the shape of ``infra/modules/foundation.bicep`` — the first
hosting-environment module in the CAS cloud deployment profile (CAS-ADR-042) —
so the virtual network, the VNet-integrated Azure Container Apps environment,
the Log Analytics workspace wired to it, and the Azure Container Registry stay
present, correctly wired, and free of leaked secrets as the module evolves.

These checks read the tracked Bicep text only — they need no Azure or Bicep
tooling, so they run in the ordinary Python test job. The authoritative
compile + lint of the module is the infra workflow's ``validate`` job
(``az bicep build`` under the error-level ``bicepconfig.json`` rules); a local
fast-path compile is provided here, skipped when neither CLI is present.

Detector logic lives in small pure helpers (``_declares_resource_type``,
``_has_delegation``, ``_output_secret_violations``, ``_strip_line_comments``)
so the control tests can prove each detector actually fires — a text-assertion
gate is only meaningful if its matchers fail on the regressions they target.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Final

import pytest

from tests.helpers.bicep import UNAVAILABLE_REASON, bicep_command, bicep_unavailable

REPO_ROOT: Final[Path] = Path(__file__).resolve().parents[2]
INFRA_DIR: Final[Path] = REPO_ROOT / "infra"
MAIN_BICEP: Final[Path] = INFRA_DIR / "main.bicep"
FOUNDATION: Final[Path] = INFRA_DIR / "modules" / "foundation.bicep"

# Resource provider types the foundation must declare.
_VNET_TYPE: Final[str] = "Microsoft.Network/virtualNetworks"
_ACA_ENV_TYPE: Final[str] = "Microsoft.App/managedEnvironments"
_LOG_ANALYTICS_TYPE: Final[str] = "Microsoft.OperationalInsights/workspaces"
_ACR_TYPE: Final[str] = "Microsoft.ContainerRegistry/registries"

# Subnet delegations the foundation must establish: the ACA infrastructure
# subnet for the managed environment, and the delegated subnet that a managed
# Postgres Flexible Server integrates into for private connectivity.
_ACA_DELEGATION: Final[str] = "Microsoft.App/environments"
_POSTGRES_DELEGATION: Final[str] = "Microsoft.DBforPostgreSQL/flexibleServers"

# A subscription / tenant / client id is a GUID; none may be hardcoded into the
# module — identity coordinates arrive as deployment parameters.
_GUID_RE: Final[re.Pattern[str]] = re.compile(
    r"\b[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}\b"
)

# Substrings that betray a secret leaking through a module output. The
# Log Analytics shared key (``listKeys().primarySharedKey``) is the most likely
# accidental leak; ACR admin and Postgres password forms round out the set.
_SECRET_TOKENS: Final[tuple[str, ...]] = (
    "listkeys",
    "sharedkey",
    "primarykey",
    "secretref",
    "administratorloginpassword",
    "adminpassword",
)


# ---------------------------------------------------------------------------
# Detectors (pure text functions — exercised by the control tests below)
# ---------------------------------------------------------------------------


def _strip_line_comments(text: str) -> str:
    """Return ``text`` with ``//`` line comments removed.

    Keeps the structure checks from passing on a commented-out stub (the
    scaffold ships a commented ``module foundation`` example). Naive but
    sufficient: the string literals these gates inspect — resource types,
    delegation service names, output expressions — never contain ``//``.
    """
    return "\n".join(re.sub(r"//.*$", "", line) for line in text.splitlines())


def _declares_resource_type(text: str, resource_type: str) -> bool:
    """True iff ``text`` declares a resource of ``resource_type``.

    Matches the Bicep ``resource <symbol> '<type>@<version>'`` declaration
    form, not a bare mention in a comment or string literal.
    """
    pattern = re.compile(r"resource\s+\w+\s+'" + re.escape(resource_type) + r"@[0-9A-Za-z-]+'")
    return pattern.search(_strip_line_comments(text)) is not None


def _has_delegation(text: str, service_name: str) -> bool:
    """True iff a subnet delegation names ``serviceName: '<service_name>'``."""
    pattern = re.compile(r"serviceName:\s*'" + re.escape(service_name) + r"'")
    return pattern.search(_strip_line_comments(text)) is not None


def _output_lines(text: str) -> list[tuple[str, str]]:
    """Return ``(name, rhs)`` for every ``output <name> <type> = <rhs>`` line."""
    pattern = re.compile(r"^\s*output\s+(\w+)\s+\w+\s*=\s*(.+?)\s*$", re.MULTILINE)
    return [(m.group(1), m.group(2)) for m in pattern.finditer(_strip_line_comments(text))]


def _output_secret_violations(text: str) -> list[tuple[str, str]]:
    """Return ``(output_name, offending_token)`` for outputs that expose a secret."""
    violations: list[tuple[str, str]] = []
    for name, rhs in _output_lines(text):
        lowered = rhs.lower()
        for token in _SECRET_TOKENS:
            if token in lowered:
                violations.append((name, token))
        if _GUID_RE.search(rhs):
            violations.append((name, "guid"))
    return violations


def _resource_block(text: str, symbol: str) -> str:
    """Return the body of the ``resource <symbol> '...' = {`` declaration.

    Slices from the resource keyword to the next top-level declaration
    (``resource`` / ``module`` / ``output`` at column 0) or end of file, so an
    assertion can be scoped to a single resource — an identity block on some
    *other* resource must not satisfy a check meant for this one. Returns ``""``
    when the symbol is not declared.
    """
    stripped = _strip_line_comments(text)
    start = re.search(rf"^resource\s+{re.escape(symbol)}\b", stripped, re.MULTILINE)
    if start is None:
        return ""
    rest = stripped[start.end() :]
    nxt = re.search(r"^(?:resource|module|output)\b", rest, re.MULTILINE)
    return rest if nxt is None else rest[: nxt.start()]


def _module_block(text: str, module_rel_path: str) -> str:
    """Return the body of the ``module <symbol> '<module_rel_path>' = {`` block.

    The same top-level slice as :func:`_resource_block`, keyed by a module's
    source path. Scopes a wiring assertion to a single module call: the
    orchestrator passes one identity output to more than one module, so a bare
    substring check would pass coincidentally against the wrong call. Returns
    ``""`` when no module wires that path.
    """
    stripped = _strip_line_comments(text)
    start = re.search(
        r"^module\s+\w+\s+'" + re.escape(module_rel_path) + r"'\s*=",
        stripped,
        re.MULTILINE,
    )
    if start is None:
        return ""
    rest = stripped[start.end() :]
    nxt = re.search(r"^(?:resource|module|output)\b", rest, re.MULTILINE)
    return rest if nxt is None else rest[: nxt.start()]


# ---------------------------------------------------------------------------
# Structural / posture gates
# ---------------------------------------------------------------------------


def test_foundation_module_exists() -> None:
    """The foundation module file the orchestrator wires must exist."""
    assert FOUNDATION.is_file(), "infra/modules/foundation.bicep missing"


def test_foundation_declares_all_required_resources() -> None:
    """The four foundation resources are all declared (none silently dropped)."""
    text = FOUNDATION.read_text(encoding="utf-8")
    assert "module registry 'registry.bicep'" in _strip_line_comments(text)
    registry = FOUNDATION.with_name("registry.bicep").read_text()
    assert _declares_resource_type(registry, _ACR_TYPE)
    assert registry.count("resource registry ") == 1
    assert "Microsoft.App/" not in registry
    for resource_type in (_VNET_TYPE, _ACA_ENV_TYPE, _LOG_ANALYTICS_TYPE):
        assert _declares_resource_type(text, resource_type), (
            f"foundation.bicep must declare a {resource_type} resource"
        )


def test_foundation_aca_environment_is_vnet_integrated() -> None:
    """The ACA environment binds an infrastructure subnet delegated to it —
    the VNet integration that is the prerequisite for private connectivity.
    """
    text = FOUNDATION.read_text(encoding="utf-8")
    assert "infrastructureSubnetId" in _strip_line_comments(text), (
        "the ACA environment must set vnetConfiguration.infrastructureSubnetId"
    )
    assert _has_delegation(text, _ACA_DELEGATION), (
        f"the ACA infrastructure subnet must delegate to {_ACA_DELEGATION}"
    )


def test_foundation_provisions_postgres_delegated_subnet() -> None:
    """The foundation owns the delegated subnet a managed Postgres Flexible
    Server integrates into — a downstream storage module consumes its id.
    """
    text = FOUNDATION.read_text(encoding="utf-8")
    assert _has_delegation(text, _POSTGRES_DELEGATION), (
        f"foundation.bicep must provision a subnet delegated to {_POSTGRES_DELEGATION}"
    )


def test_foundation_logs_wired_to_workspace() -> None:
    """The ACA environment routes application logs to the Log Analytics
    workspace (the workspace is not provisioned then left unwired).
    """
    text = _strip_line_comments(FOUNDATION.read_text(encoding="utf-8"))
    assert "appLogsConfiguration" in text, "the ACA environment must declare appLogsConfiguration"
    assert re.search(r"destination:\s*'log-analytics'", text), (
        "appLogsConfiguration.destination must be 'log-analytics'"
    )
    assert "customerId" in text, "appLogsConfiguration must wire the workspace customerId"


def test_foundation_keeps_logs_for_sixty_days() -> None:
    """The workspace keeps logs for 60 days, and nothing shortens it.

    The record of who calls each operation lives only in these logs, and it has
    to outlast the notice given before a breaking change.
    """
    text = _strip_line_comments(FOUNDATION.read_text(encoding="utf-8"))
    assert re.search(r"^param logAnalyticsRetentionDays int = 60$", text, re.MULTILINE)
    assert re.search(r"^\s+retentionInDays: logAnalyticsRetentionDays$", text, re.MULTILINE)
    for template in INFRA_DIR.rglob("*.bicep*"):
        if template != FOUNDATION:
            assert "logAnalyticsRetentionDays" not in template.read_text(encoding="utf-8"), (
                f"{template.name} overrides the workspace retention"
            )


def test_foundation_acr_admin_user_disabled() -> None:
    """The ACR keeps the admin user disabled — auth is via managed identity /
    RBAC, not a stored admin credential (the OIDC, no-stored-secret posture).
    """
    text = _strip_line_comments(FOUNDATION.with_name("registry.bicep").read_text())
    assert "anonymousPullEnabled: false" in text
    assert re.search(r"adminUserEnabled:\s*false", text), "the ACR must set adminUserEnabled: false"
    assert not re.search(r"adminUserEnabled:\s*true", text), (
        "the ACR must not enable the admin user"
    )


def test_foundation_exposes_required_outputs() -> None:
    """Downstream modules compose through the foundation's outputs: ACA env id
    and default domain, ACR login server, and both subnet ids.
    """
    names = [name for name, _ in _output_lines(FOUNDATION.read_text(encoding="utf-8"))]
    lowered = [n.lower() for n in names]
    assert any("environment" in n and "id" in n for n in lowered), (
        f"missing an ACA environment id output; have {names}"
    )
    assert any("domain" in n for n in lowered), (
        f"missing an ACA default-domain output; have {names}"
    )
    assert any("loginserver" in n for n in lowered), (
        f"missing an ACR login-server output; have {names}"
    )
    subnet_outputs = [n for n in lowered if "subnet" in n]
    assert len(subnet_outputs) >= 2, (
        f"expected >=2 subnet-id outputs (ACA + Postgres); have {names}"
    )


def test_foundation_exposes_vnet_id_output() -> None:
    """The foundation exposes the virtual network's resource id — the relational
    store module needs it to link its private DNS zone to the VNet, and a
    consumer should compose through a named output rather than string-splitting a
    subnet id.
    """
    names = [name for name, _ in _output_lines(FOUNDATION.read_text(encoding="utf-8"))]
    lowered = [n.lower() for n in names]
    assert any("vnet" in n and "id" in n for n in lowered), (
        f"missing a VNet id output; have {names}"
    )


def test_foundation_exposes_log_analytics_workspace_id_output() -> None:
    """The foundation exposes the Log Analytics workspace's resource id.

    The workspace backs the ACA environment's application logs; exposing its id
    lets a downstream module (e.g. the APIM facade's diagnostic settings) route
    its own resource logs to the same workspace, composing through a named output
    rather than re-deriving the id. Without this seam a consumer would have to
    hard-code the workspace id — an F-class regression.
    """
    outputs = _output_lines(FOUNDATION.read_text(encoding="utf-8"))
    assert any("logAnalytics.id" in rhs for _, rhs in outputs), (
        "missing a Log Analytics workspace id output (RHS referencing "
        f"logAnalytics.id); have {[(n, r) for n, r in outputs]}"
    )


def test_foundation_exposes_log_analytics_customer_id_output() -> None:
    """The foundation also exposes the workspace's customer (workspace) id — the
    GUID the log query APIs address the workspace by, distinct from its ARM
    resource id. The maintenance workflow's failure diagnostics resolve it from
    the deployment outputs to query the job's system logs; without the output
    the workflow would have to re-derive the workspace name, a second source of
    truth that drifts silently.
    """
    outputs = _output_lines(FOUNDATION.read_text(encoding="utf-8"))
    assert any("logAnalytics.properties.customerId" in rhs for _, rhs in outputs), (
        "missing a Log Analytics customer id output (RHS referencing "
        f"logAnalytics.properties.customerId); have {[(n, r) for n, r in outputs]}"
    )


def test_main_bicep_reexports_log_analytics_customer_id() -> None:
    """The orchestrator re-exports the customer id at subscription scope, where
    the maintenance workflow reads deployment outputs (``az deployment sub
    show``). A foundation-only output never reaches that scope, so this
    re-export is what keeps the failure-diagnostics query resolvable.
    """
    text = _strip_line_comments(MAIN_BICEP.read_text(encoding="utf-8"))
    assert (
        "output logAnalyticsCustomerId string = foundation.outputs.logAnalyticsCustomerId" in text
    ), "main.bicep must re-export logAnalyticsCustomerId for the maintenance workflow"


def test_foundation_outputs_contain_no_secrets() -> None:
    """No module output exposes a secret (shared key, admin password) or a
    hardcoded identity GUID — a local mirror of the bicep
    ``outputs-should-not-contain-secrets`` rule.
    """
    violations = _output_secret_violations(FOUNDATION.read_text(encoding="utf-8"))
    assert not violations, f"secret-bearing outputs: {violations}"


def test_foundation_parameterizes_location_no_hardcoded_identity() -> None:
    """Location is a parameter (not a hardcoded region) and no identity GUID is
    baked into the module — mirrors ``no-hardcoded-location`` and the scaffold
    identity check.
    """
    text = FOUNDATION.read_text(encoding="utf-8")
    assert re.search(r"param\s+location\s+string", text), (
        "foundation.bicep must take a `location` string parameter"
    )
    assert not _GUID_RE.search(text), "foundation.bicep must not hardcode an identity GUID"


def test_foundation_is_not_subscription_scoped() -> None:
    """The module is resource-group scoped (the Bicep default): the orchestrator
    deploys it with ``scope: rg``, so a subscription/MG/tenant targetScope here
    would break the wiring.
    """
    text = _strip_line_comments(FOUNDATION.read_text(encoding="utf-8"))
    assert not re.search(r"targetScope\s*=\s*'subscription'", text), (
        "foundation.bicep is a resource-group module; it must not target the subscription"
    )
    assert not re.search(r"targetScope\s*=\s*'(managementGroup|tenant)'", text), (
        "foundation.bicep must not target the management-group or tenant scope"
    )


def test_main_bicep_wires_foundation_module() -> None:
    """The orchestrator wires the foundation module live (not the commented
    stub) and scopes it to the resource group.

    The scope assertion reads this module's own call body: every module in the
    orchestrator carries ``scope: rg``, so a whole-file search stays green even
    when this one has lost the line.
    """
    block = _module_block(MAIN_BICEP.read_text(encoding="utf-8"), "modules/foundation.bicep")
    assert block, "main.bicep must wire a live module from modules/foundation.bicep"
    assert re.search(r"scope:\s*rg\b", block), "the foundation module must be scoped to rg"


def test_foundation_aca_environment_registers_bff_identity() -> None:
    """The ACA environment registers the BFF user-assigned identity, keyed by the
    ``bffIdentityId`` parameter. Without this registration the environment is
    created bare and the custom-domains certificate binding fails at deploy time
    with ``ManagedEnvironmentIdentityNotExist``.
    """
    text = FOUNDATION.read_text(encoding="utf-8")
    assert re.search(r"param\s+bffIdentityId\s+string", text), (
        "foundation.bicep must take a `bffIdentityId` string parameter"
    )
    block = _resource_block(text, "acaEnvironment")
    assert block, "could not locate the acaEnvironment resource block"
    assert re.search(r"type:\s*'UserAssigned'", block), (
        "the ACA environment must declare a UserAssigned managed identity"
    )
    assert "userAssignedIdentities" in block, (
        "the ACA environment identity must set a userAssignedIdentities map"
    )
    assert "${bffIdentityId}" in block, (
        "the userAssignedIdentities map must be keyed by the bffIdentityId parameter"
    )


def test_main_bicep_wires_bff_identity_into_foundation() -> None:
    """The orchestrator feeds the BFF identity id from the identity module into
    the foundation module — the wiring that registers the identity on the ACA
    environment. Scoped to the foundation module block because main.bicep passes
    the same output to the custom-domains module too, so a bare substring check
    would pass coincidentally against the wrong call.
    """
    block = _module_block(MAIN_BICEP.read_text(encoding="utf-8"), "modules/foundation.bicep")
    assert block, "could not locate the foundation module block in main.bicep"
    assert re.search(r"bffIdentityId:\s*identity\.outputs\.bffIdentityId", block), (
        "the foundation module must receive bffIdentityId from identity.outputs"
    )


@pytest.mark.skipif(bicep_unavailable(), reason=UNAVAILABLE_REASON)
def test_foundation_module_compiles(tmp_path: Path) -> None:
    """The foundation module compiles to ARM JSON with no error (local fast
    check; the infra workflow validate job is the authoritative gate).
    """
    outfile = tmp_path / "foundation.json"
    cmd = bicep_command("build", FOUNDATION, outfile)
    assert cmd is not None
    proc = subprocess.run(cmd, capture_output=True, text=True)
    assert proc.returncode == 0, f"bicep build failed:\n{proc.stderr}"


# ---------------------------------------------------------------------------
# Anti-coincidental-pass controls
#
# These verify the detectors above actually fire on the regressions they
# target, NOT that any specific module text is clean. Without them, a broken
# regex would let every structural gate pass coincidentally.
# ---------------------------------------------------------------------------


def test_resource_type_detector_controls() -> None:
    """``_declares_resource_type`` catches a real declaration, rejects a comment."""
    declared = "resource cae 'Microsoft.App/managedEnvironments@2024-03-01' = {\n  name: 'x'\n}\n"
    commented = "// resource cae 'Microsoft.App/managedEnvironments@2024-03-01' = {\n"
    assert _declares_resource_type(declared, _ACA_ENV_TYPE)
    assert not _declares_resource_type(commented, _ACA_ENV_TYPE)


def test_delegation_detector_controls() -> None:
    """``_has_delegation`` catches a named delegation, rejects an empty list."""
    with_deleg = (
        "delegations: [ { name: 'd', properties: "
        "{ serviceName: 'Microsoft.DBforPostgreSQL/flexibleServers' } } ]"
    )
    without = "delegations: []"
    assert _has_delegation(with_deleg, _POSTGRES_DELEGATION)
    assert not _has_delegation(without, _POSTGRES_DELEGATION)


def test_secret_output_detector_controls() -> None:
    """The secret scan flags a ``listKeys()`` output, passes a clean one."""
    leak = "output k string = la.listKeys().primarySharedKey\n"
    clean = "output d string = env.properties.defaultDomain\n"
    assert _output_secret_violations(leak), "secret detector failed to flag a listKeys output"
    assert not _output_secret_violations(clean), "secret detector false-positived on a clean output"


def test_comment_stripper_controls() -> None:
    """``_strip_line_comments`` removes a commented module stub, keeps a live one."""
    commented = "  // module foundation 'modules/foundation.bicep' = {"
    assert "module foundation" not in _strip_line_comments(commented)
    live = "module foundation 'modules/foundation.bicep' = {"
    assert "module foundation" in _strip_line_comments(live)


def test_resource_block_detector_controls() -> None:
    """``_resource_block`` returns one resource's body and does not bleed into the
    next; returns "" for an absent symbol.
    """
    sample = (
        "resource a 'X@2024-01-01' = {\n"
        "  identity: { type: 'UserAssigned' }\n"
        "}\n"
        "resource b 'Y@2024-01-01' = {\n"
        "  name: 'sentinel'\n"
        "}\n"
    )
    a_block = _resource_block(sample, "a")
    assert "UserAssigned" in a_block, "the slice must contain resource a's own body"
    assert "sentinel" not in a_block, "the slice must not bleed into resource b"
    assert _resource_block(sample, "missing") == ""


def test_module_block_detector_controls() -> None:
    """``_module_block`` isolates one module call from another that shares a param
    expression — the foundation-vs-custom-domains coincidence the wiring gate must
    defeat; returns "" for an unwired path.

    The neighbour also carries ``scope: rg``, which every module in the
    orchestrator does: the wiring gate reads that line out of this slice, so the
    slice must not borrow it from the module declared next.
    """
    sample = (
        "module foundation 'modules/foundation.bicep' = {\n"
        "  params: {\n"
        "    bffIdentityId: identity.outputs.bffIdentityId\n"
        "  }\n"
        "}\n"
        "module customDomains 'modules/custom-domains.bicep' = {\n"
        "  scope: rg\n"
        "  params: {\n"
        "    bffIdentityId: identity.outputs.bffIdentityId\n"
        "    sentinel: true\n"
        "  }\n"
        "}\n"
    )
    fb = _module_block(sample, "modules/foundation.bicep")
    assert "bffIdentityId" in fb, "the slice must contain the foundation params"
    assert "sentinel" not in fb, "the slice must not bleed into the custom-domains block"
    assert "scope: rg" not in fb, "the slice must not borrow the custom-domains block's scope line"
    assert _module_block(sample, "modules/missing.bicep") == ""

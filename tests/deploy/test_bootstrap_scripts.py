"""Structural and idempotency gate for the per-tenant bootstrap scripts.

Locks the shape of ``deploy/bootstrap/*.sh`` — the idempotent operator scripts
that codify the one-time per-tenant cloud bring-up that is not expressible as
subscription Bicep: the Entra app registrations and admin consent, the Key
Vault secret and certificate load, the document-store vault seed (CAS-ADR-043),
and the provider-agnostic DNS record emission. The cloud deployment profile
these scripts bring up is recorded in CAS-ADR-042.

The scripts replace hand-run runbook procedures with executable code that
converges on re-run. These checks read the tracked scripts only — no Azure
tooling and no live tenant — so they run in the ordinary Python test job. They
assert the scripts carry the right verbs and idempotency guards; executing them
against a tenant is out of scope for CI, exactly as the runbook gate
``tests/infra/test_entra_registrations.py`` is.
"""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import subprocess
import sys
import uuid
from collections.abc import Callable
from copy import deepcopy
from functools import cache
from pathlib import Path
from typing import Final

import pytest

from tests.deploy._preflight_harness import _BASH_BIN_PARAMS

REPO_ROOT: Final[Path] = Path(__file__).resolve().parents[2]
BOOTSTRAP_DIR: Final[Path] = REPO_ROOT / "deploy" / "bootstrap"
ENTRA: Final[Path] = BOOTSTRAP_DIR / "entra-app-registrations.sh"
KEY_VAULT: Final[Path] = BOOTSTRAP_DIR / "load-key-vault-secrets.sh"
VAULT_SEED: Final[Path] = BOOTSTRAP_DIR / "seed-vault-source.sh"
DNS: Final[Path] = BOOTSTRAP_DIR / "emit-dns-records.sh"
DEPLOY_IDENTITY: Final[Path] = BOOTSTRAP_DIR / "deploy-identity-roles.sh"
EXPIRY_NOTICE: Final[Path] = BOOTSTRAP_DIR / "set-certificate-expiry-notice.sh"
MODEL_CATALOG: Final[Path] = BOOTSTRAP_DIR / "model-catalog-identity.sh"
SCRIPTS: Final[tuple[Path, ...]] = (
    ENTRA,
    KEY_VAULT,
    VAULT_SEED,
    DNS,
    DEPLOY_IDENTITY,
    EXPIRY_NOTICE,
    MODEL_CATALOG,
)

PROCESS_DIR: Final[Path] = REPO_ROOT / "docs" / "process"
STAGES_DOC: Final[Path] = PROCESS_DIR / "cloud-deploy-stages.md"

# Each runbook documents a step whose executable substance is its codified
# script (Cloud Deployment Discipline, Principle 3).
_RUNBOOK_TO_SCRIPT: Final[dict[str, str]] = {
    "entra-app-registrations.md": "entra-app-registrations.sh",
    "key-vault-secrets.md": "load-key-vault-secrets.sh",
    "sharepoint-vault-source.md": "seed-vault-source.sh",
    "custom-domains-dns.md": "emit-dns-records.sh",
    "azure-deployment.md": "deploy-identity-roles.sh",
}

_GUID_RE: Final[re.Pattern[str]] = re.compile(
    r"\b[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}\b"
)

# DNS-provider API surfaces the emitter must never call — it computes records
# and the operator publishes them in whatever provider the tenant uses.
_DNS_PROVIDER_TOKENS: Final[tuple[str, ...]] = (
    r"route\s*53",
    r"\baws\b",
    r"az network dns",
    r"\bcloudflare\b",
    r"resolve-dnsname",
    r"gcloud dns",
)


def _git_owner() -> str | None:
    """Derive the repository owner from the origin remote, or ``None``."""
    try:
        url = subprocess.run(
            ["git", "-C", str(REPO_ROOT), "remote", "get-url", "origin"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
    except subprocess.CalledProcessError, FileNotFoundError:
        return None
    match = re.search(r"[:/]([^/]+)/[^/]+?(?:\.git)?$", url)
    return match.group(1) if match else None


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _uncommented_invocations(text: str, token: str) -> list[str]:
    """Every real command invocation of ``token``, each joined across its
    trailing-backslash line continuations into a single string.

    A ``#`` comment that merely names ``token`` in prose (e.g.
    ``like --identifier-uris earlier``) is not a command and is excluded — a
    line-oriented scan, not a bare ``re.findall`` for the token, is what keeps
    such a mention from being mistaken for an actual use of the flag.
    """
    lines = text.splitlines()
    invocations: list[str] = []
    for i, line in enumerate(lines):
        if token not in line or line.lstrip().startswith("#"):
            continue
        parts = [line]
        j = i
        while lines[j].rstrip().endswith("\\") and j + 1 < len(lines):
            j += 1
            parts.append(lines[j])
        invocations.append(" ".join(part.strip().rstrip("\\").strip() for part in parts))
    return invocations


def test_all_four_scripts_exist_and_are_executable() -> None:
    """The bootstrap surface every later orchestration step assumes."""
    for script in SCRIPTS:
        assert script.is_file(), f"{script.relative_to(REPO_ROOT)} missing"
        assert os.access(script, os.X_OK), f"{script.name} is not executable (chmod +x)"


def test_scripts_have_strict_bash_preamble() -> None:
    """Each script is bash with strict-mode error handling, so a failed ``az``
    call aborts rather than silently continuing.
    """
    for script in SCRIPTS:
        text = _text(script)
        assert text.startswith("#!/usr/bin/env bash"), (
            f"{script.name} must start with #!/usr/bin/env bash"
        )
        assert "set -euo pipefail" in text, f"{script.name} must `set -euo pipefail`"


def test_scripts_parse_under_bash_n() -> None:
    """Every script parses without executing — catches syntax breakage."""
    bash = shutil.which("bash")
    assert bash, "bash not found (required to validate the bootstrap scripts)"
    for script in SCRIPTS:
        proc = subprocess.run([bash, "-n", str(script)], capture_output=True, text=True)
        assert proc.returncode == 0, f"{script.name} fails bash -n:\n{proc.stderr}"


@pytest.mark.skipif(shutil.which("shellcheck") is None, reason="shellcheck absent")
def test_scripts_lint_clean() -> None:
    """Deeper static safety when shellcheck is available."""
    for script in SCRIPTS:
        proc = subprocess.run(["shellcheck", str(script)], capture_output=True, text=True)
        assert proc.returncode == 0, f"{script.name} shellcheck findings:\n{proc.stdout}"


def test_scripts_have_no_hardcoded_identity_or_secret() -> None:
    """No GUID, personal path, or repository-owner literal lives in any script —
    identity is resolved at run time and secrets arrive through the environment.
    """
    owner = _git_owner()
    for script in SCRIPTS:
        text = _text(script)
        assert not _GUID_RE.search(text), f"{script.name} hardcodes a GUID; resolve it at run time"
        assert "/Users/" not in text, f"{script.name} hardcodes a personal path"
        if owner:
            assert owner.lower() not in text.lower(), (
                f"{script.name} hardcodes the repository owner"
            )


def test_entra_script_is_idempotent_lookup_then_create() -> None:
    """The Entra script looks up an existing registration before creating one
    and guards the create with an emptiness test, so a re-run reconciles rather
    than duplicating, and it grants admin consent.
    """
    text = _text(ENTRA)
    assert "az ad app list" in text, "entra script must look up existing registrations first"
    assert "az ad app create" in text, "entra script must create the registrations"
    assert text.index("az ad app list") < text.index("az ad app create"), (
        "entra script must look up before creating (idempotent guard)"
    )
    assert re.search(r"if\s+\[\s+-z\s+", text), (
        "entra script must guard the create with an emptiness test (lookup-then-create)"
    )
    assert any(
        '"${RECONCILE}" permission "${BFF_OBJECT_ID}" "${BFF_SP_ID}" '
        '"${SAGE_APP_ID}" "${SAGE_SP_ID}" "${ACCESS_SCOPE_ID}" Sage.Access' in call
        for call in _uncommented_invocations(text, '"${RECONCILE}" permission')
    )


def test_entra_script_sets_v2_access_token_version() -> None:
    """The SAGE resource-server PATCH pins the app registration to access-token
    **v2** (``requestedAccessTokenVersion: 2``).

    Without it, a token minted for the SAGE audience via the v2 ``/.default``
    endpoint — which the post-deploy preflight probe uses — is still issued as v1,
    whose ``sts.windows.net`` issuer APIM and the SAGE backend reject. Codifying
    the setting here keeps a fresh-tenant bring-up or a re-provision from
    regressing (CAS-ADR-042).
    """
    text = _text(BOOTSTRAP_DIR / "entra-reconcile.py")
    # Anchor on the JSON ``key: 2`` form so a prose mention ("set it to 2") cannot
    # satisfy the gate; the optional backslash absorbs the script's escaped quote.
    assert re.search(r'requestedAccessTokenVersion\\?"\s*:\s*2', text), (
        'entra script must set "requestedAccessTokenVersion": 2 in the SAGE api PATCH '
        "so the /.default token is issued as v2"
    )


def test_entra_script_emits_parameter_coordinates() -> None:
    """The Entra script emits the ``sageAudience`` and ``bffOidcClientId`` it
    produced, so the operator feeds them straight into the parameter set instead
    of hand-copying GUIDs.
    """
    # Anchor on the emit statements, not prose: a header comment that *mentions*
    # the coordinates must not let a script that never emits them pass.
    echoed = "\n".join(
        line.strip() for line in _text(ENTRA).splitlines() if line.lstrip().startswith("echo")
    )
    assert "sageAudience" in echoed and "api://" in echoed, (
        "entra script must echo the sageAudience coordinate (api://<app-id>)"
    )
    assert "bffOidcClientId" in echoed, "entra script must echo the bffOidcClientId coordinate"


def test_entra_script_creates_public_client_registration() -> None:
    """The Entra script provisions a third registration for the MCP client:
    auth-code + PKCE, no secret (CAS-ADR-042). It follows the same
    lookup-then-create idempotency guard as the SAGE and BFF registrations, uses
    the public-client redirect-uri platform (never the confidential/web one a
    secret-bearing client would use), creates its service principal, and is
    granted + admin-consented the same delegated SAGE.Access scope.
    """
    text = _text(ENTRA)
    assert "az ad app list" in text and "az ad app create" in text, (
        "entra script must look up existing registrations before creating one"
    )
    # A third lookup-then-create pair distinct from the SAGE/BFF ones above:
    # at least three list/create/emptiness-guard occurrences in total.
    assert text.count("az ad app list") >= 3, (
        "entra script must look up a third registration (the public MCP client)"
    )
    assert text.count("az ad app create") >= 3, (
        "entra script must create a third registration (the public MCP client)"
    )
    assert len(re.findall(r"if\s+\[\s+-z\s+", text)) >= 3, (
        "the public-client create must be guarded by its own emptiness test"
    )
    assert "--public-client-redirect-uris" in text, (
        "the MCP client must register via --public-client-redirect-uris "
        "(auth-code + PKCE, no secret) — not --web-redirect-uris"
    )
    assert any(
        '"${MCP_CLIENT_APP_ID}"' in call for call in _uncommented_invocations(text, "ensure_sp")
    ), "entra script must ensure a service principal for the public MCP client too"
    assert any(
        '"${RECONCILE}" permission "${MCP_OBJECT_ID}" "${MCP_CLIENT_SP_ID}" '
        '"${SAGE_APP_ID}" "${SAGE_SP_ID}" "${ACCESS_SCOPE_ID}" Sage.Access' in call
        for call in _uncommented_invocations(text, '"${RECONCILE}" permission')
    )


def test_entra_script_grants_offline_access_to_mcp_client() -> None:
    """The public MCP client is granted the OIDC ``offline_access`` permission so
    Entra issues a refresh token — without it the client's v2 access token
    (60–90 min) expires and the only way to renew the session is a fresh
    ``/authorize`` round trip (CAS-ADR-042). ``offline_access`` is a Microsoft
    Graph delegated permission, so it is granted against Graph's first-party
    service principal, and both Graph's app id and the scope id are resolved from
    the tenant at run time — never hardcoded, matching the no-GUID-literal
    discipline the GUID gate enforces.
    """
    text = _text(ENTRA)
    assert "offline_access" in text, (
        "the MCP client must be granted the offline_access delegated permission"
    )
    assert "OFFLINE_ACCESS_SCOPE_ID" in text, (
        "the offline_access scope id must be resolved at run time, not hardcoded"
    )
    assert "displayName eq 'Microsoft Graph'" in text, (
        "offline_access is a Microsoft Graph permission — resolve Graph's own "
        "service principal to grant it, not the SAGE resource server"
    )


def test_entra_script_explicitly_grants_offline_access_consent(
    first_entra_run: Callable[..., tuple],
) -> None:
    """The actual MCP grant must name Graph's SP object ID and offline_access."""
    result, _, state = first_entra_run()
    assert result.returncode == 0, result.stderr
    graph = next(s for s in state["sps"] if s["displayName"] == "Microsoft Graph")
    grants = [
        g
        for g in state["grants"]
        if g["clientId"] == _sp_of(state, _MCP_APP)["id"] and g["resourceId"] == graph["id"]
    ]
    assert len(grants) == 1 and grants[0]["scope"] == "offline_access"
    assert grants[0]["consentType"] == "AllPrincipals" and grants[0]["principalId"] is None


def test_entra_script_registers_mcp_loopback_redirect() -> None:
    """The public MCP client's required redirect set is built from the
    env-resolved ``MCP_CLIENT_REDIRECT_URI`` entries plus the desktop loopback
    (``http://localhost/callback``) a browser-context client needs for its
    auth-code/PKCE callback (CAS-ADR-042), and every
    ``--public-client-redirect-uris`` invocation writes a set derived from it:
    the required set itself on create, its union with the live set on update.

    The executed bootstrap tests observe the registered URIs; this anchors the
    codified form the runbook mirrors.
    """
    text = _text(ENTRA)
    required = re.search(
        r"<<<\"\$\(unique_lines \"\$\{MCP_REQUIRED_INPUT\[@\]\}\" \"http://localhost/callback\"\)\"",
        text,
    )
    assert required, (
        "the required MCP redirect set must be the MCP_CLIENT_REDIRECT_URI entries "
        "plus the http://localhost/callback loopback"
    )
    assert '<<<"${MCP_CLIENT_REDIRECT_URI},"' in text, (
        "MCP_REQUIRED_INPUT must be split from MCP_CLIENT_REDIRECT_URI"
    )
    invocations = _uncommented_invocations(text, "--public-client-redirect-uris")
    assert len(invocations) == 2, "expected one create and one update invocation"
    create, update = invocations
    assert create.startswith('--public-client-redirect-uris "${MCP_REQUIRED_REDIRECTS[@]}"'), (
        "a new MCP client registration must receive exactly the required set"
    )
    assert update.startswith('--public-client-redirect-uris "${MCP_REDIRECTS[@]}"'), (
        "an existing MCP client registration must receive the merged set"
    )
    assert re.search(
        r'merged_redirect_uris "\$\{MCP_CLIENT_APP_ID\}" publicClient'
        r'\s*\\?\s*"\$\{MCP_REQUIRED_REDIRECTS\[@\]\}"',
        text,
    ), "the merged set must union the live public-client set with the required set"


def test_entra_script_declares_all_sage_identifier_uris() -> None:
    """The SAGE resource server declares all FOUR identifier URIs in one update:
    the ``api://<app-id>`` audience URI, the ``https://<SAGE_PUBLIC_HOSTNAME>``
    custom-domain identity, and the two MCP-mount forms of that identity — with
    the hostname arriving as required environment.

    The https identities are what let a standards MCP client through Entra: the
    client sends an RFC 8707 ``resource`` parameter with ``/authorize``, and
    Entra rejects the request (AADSTS9010010, ``invalid_target``) unless that
    parameter IS a registered identifier URI of the scope's app — same-origin is
    not enough; the match is byte-for-byte (verified live: the bare host minted
    a code while the unregistered ``/mcp`` form was rejected, then ``/mcp``
    after registration). A client is steered to the mount URI by the mount's
    protected-resource metadata, so the mount forms are the resources clients
    actually request; the bare host remains the scope prefix. The retired SSE
    transport's ``/sse`` endpoint forms must stay OUT of the set: the endpoints
    no longer exist, and a registered identity for a dead path is an identity
    a client can acquire a token for but never use. ``--identifier-uris`` is a
    declarative full-set replace, so every URI must be passed together on every
    invocation or a re-bootstrap drops some (and re-running the updated script
    is itself the live-tenant trim).
    """
    text = _text(ENTRA)
    assert re.search(r':\s*"\$\{SAGE_PUBLIC_HOSTNAME:\?', text), (
        "entra script must require SAGE_PUBLIC_HOSTNAME in the environment "
        "(the public sage custom domain the https identifier URIs are built from)"
    )
    # Comment-aware and continuation-aware: gather each real (non-``#``)
    # ``--identifier-uris`` invocation, joined across its backslash-continued
    # lines. A prose comment that merely names the flag (e.g. "like
    # --identifier-uris earlier") is not an invocation and must not be counted
    # as one — that phantom match previously failed this gate on a comment.
    uri_invocations = _uncommented_invocations(text, "--identifier-uris")
    assert uri_invocations, "entra script must pass --identifier-uris"
    required = {
        "api://${SAGE_APP_ID}": (
            "the api://<app-id> audience URI (the BFF delegated-token and preflight token target)"
        ),
        '"https://${SAGE_PUBLIC_HOSTNAME}"': (
            "the bare-host https identity (the scope prefix the facade advertises)"
        ),
        '"https://${SAGE_PUBLIC_HOSTNAME}/mcp"': (
            "the /mcp mount identity (the path-inserted PRM resource and the "
            "canonical server URI a spec-following client sends)"
        ),
        '"https://${SAGE_PUBLIC_HOSTNAME}/mcp_maint"': (
            "the /mcp_maint mount identity (the maintenance surface's canonical server URI)"
        ),
    }
    forbidden = ("/mcp/sse", "/mcp_maint/sse", "/mcp_admin")
    for flat in uri_invocations:
        for needle, why in required.items():
            assert needle in flat, (
                f"every --identifier-uris invocation must declare {why} — the "
                "flag is a full-set replace, so omitting it here regresses the "
                "tenant to AADSTS9010010 at /authorize"
            )
        for dead in forbidden:
            assert dead not in flat, (
                f"identifier URI for the retired SSE endpoint {dead!r} must not "
                "be re-registered — the transport is gone and the full-set "
                "replace is how the live tenant stays trimmed"
            )


def test_identifier_uris_gate_ignores_comment_mentions() -> None:
    """The invocation scan behind the identifier-uris gate counts a real command
    line as an invocation and a ``#`` comment that merely names the flag as
    prose — the distinction that keeps a comment like ``like --identifier-uris
    earlier`` from failing the gate as a phantom invocation, while still joining
    a real invocation across its backslash continuations.
    """
    text = (
        "# replace, like --identifier-uris earlier -- a future addition\n"
        'az ad app update --id "$X" \\\n'
        '  --identifier-uris "api://$X" "https://$H" \\\n'
        '    "https://$H/mcp"\n'
    )
    invocations = _uncommented_invocations(text, "--identifier-uris")
    assert invocations == ['--identifier-uris "api://$X" "https://$H" "https://$H/mcp"'], (
        "the comment mention must be excluded and the real invocation joined"
    )


def test_entra_script_provisions_group_idempotently() -> None:
    """The Entra script provisions the single ADR-044 provisioning group
    lookup-then-create, so it converges regardless of whether a companion
    bootstrap step already created the group on a prior run (whichever lands
    first creates it; the other reconciles).
    """
    text = _text(ENTRA)
    assert "az ad group list" in text, "entra script must look up an existing provisioning group"
    assert "az ad group create" in text, "entra script must create the provisioning group"
    assert text.index("az ad group list") < text.index("az ad group create"), (
        "entra script must look up the group before creating it (idempotent guard)"
    )
    assert re.search(r"if\s+\[\s+-z\s+.*\n(?:.*\n){0,4}?.*az ad group create", text), (
        "the group create must be guarded by an emptiness test on the lookup result"
    )


def test_entra_script_shares_default_access_role_id() -> None:
    """The default-access app-role id is computed once and reused by every
    client-gating step (BFF and public MCP client alike) — no GUID-shaped
    literal, and no duplicated computation to drift out of sync.
    """
    text = _text(ENTRA)
    assert text.count("DEFAULT_ACCESS_APP_ROLE_ID=") == 1, (
        "the default-access app-role id must be computed exactly once and reused"
    )
    assert text.count("${DEFAULT_ACCESS_APP_ROLE_ID}") >= 2, (
        "both the BFF and MCP-client gates must reference the shared DEFAULT_ACCESS_APP_ROLE_ID"
    )


def _gate_invocations(text: str) -> list[str]:
    """The uncommented ``ensure_group_gate`` calls, excluding its definition."""
    return [
        call
        for call in _uncommented_invocations(text, "ensure_group_gate")
        if not call.startswith("ensure_group_gate()")
    ]


def _gate_helper_body(text: str) -> str:
    match = re.search(r"^ensure_group_gate\(\) \{\n(.*?)^\}", text, re.MULTILINE | re.DOTALL)
    assert match, "entra script must define the ensure_group_gate helper"
    return match.group(1)


def test_entra_script_gates_bff_on_group() -> None:
    """The BFF confidential client is gated by the same provisioning group as
    the public MCP client and the SAGE resource (CAS-ADR-044), through the one
    gate helper: the group is assigned to the BFF's default-access role on its
    appRoleAssignedTo collection, then app-role assignment is required -- in
    that order, so the gate never locks out an empty allowlist.

    The executed bootstrap tests observe the resulting directory state and the
    call order; this anchors the codified form the runbook mirrors.
    """
    text = _text(ENTRA)
    assert any(
        '"${BFF_SP_ID}"' in call and '"${DEFAULT_ACCESS_APP_ROLE_ID}"' in call
        for call in _gate_invocations(text)
    ), "entra script must gate the BFF service principal on its default-access role"
    body = _gate_helper_body(text)
    # Anchor on the request body, never prose: the assignment carries the
    # principalId/resourceId/appRoleId triple, targeting the shared group.
    assert "appRoleAssignedTo" in body, "the gate must assign via appRoleAssignedTo"
    for key in ("principalId", "resourceId", "appRoleId", "PROVISIONING_GROUP_ID"):
        assert key in body, f"the gate's assignment body must carry {key}"
    assert re.search(r'appRoleAssignmentRequired"\s*:\s*true', body), (
        'the gate must PATCH "appRoleAssignmentRequired": true'
    )
    assert body.index("--method POST") < body.index("appRoleAssignmentRequired"), (
        "the group assignment must precede appRoleAssignmentRequired, so the "
        "gate never engages before its allowlist exists"
    )


def test_entra_script_gates_public_client_on_group() -> None:
    """The public MCP client is gated by the same provisioning group as the
    browser client and the SAGE resource (CAS-ADR-044), through the same gate
    helper on its default-access role.
    """
    text = _text(ENTRA)
    assert any(
        '"${MCP_CLIENT_SP_ID}"' in call and '"${DEFAULT_ACCESS_APP_ROLE_ID}"' in call
        for call in _gate_invocations(text)
    ), "entra script must gate the public MCP client's service principal on its default-access role"
    assert any(
        '"${SAGE_SP_ID}"' in call and '"${SAGE_READWRITE_ROLE_ID}"' in call
        for call in _gate_invocations(text)
    ), "entra script must gate the SAGE resource service principal on the Sage.ReadWrite role"


def test_entra_script_emits_mcp_client_id_coordinate() -> None:
    """The Entra script emits the ``mcpClientId`` coordinate for the public MCP
    client it created, alongside sageAudience and bffOidcClientId, so the
    operator pastes it straight into the parameter set.
    """
    echoed = "\n".join(
        line.strip() for line in _text(ENTRA).splitlines() if line.lstrip().startswith("echo")
    )
    assert "mcpClientId" in echoed, "entra script must echo the mcpClientId coordinate"


# --- Executed Entra bootstrap -------------------------------------------------
#
# The structural checks above read the script; these run it, under bash, against
# a stateful stand-in for the Azure CLI's Entra surface (``_fake_entra_az.py``)
# that holds a model directory: applications, service principals, groups and
# app-role assignments. Assertions read the final directory state and the
# recorded call sequence, so they observe what a run actually does to a tenant.

FAKE_ENTRA_AZ: Final[Path] = Path(__file__).with_name("_fake_entra_az.py")
_SAGE_APP: Final[str] = "sage-resource-server"
_BFF_APP: Final[str] = "cas-bff"
_MCP_APP: Final[str] = "cas-mcp-client"
_GROUP: Final[str] = "cas-sage-users"


def _seed_directory() -> dict:
    """A tenant holding only Microsoft Graph's first-party service principal."""
    return {
        "apps": [],
        "sps": [
            {
                "id": str(uuid.uuid4()),
                "appId": str(uuid.uuid4()),
                "displayName": "Microsoft Graph",
                "appRoleAssignmentRequired": False,
                "oauth2PermissionScopes": [{"id": str(uuid.uuid4()), "value": "offline_access"}],
            }
        ],
        "groups": [],
        "assignments": [],
        "faults": [],
    }


def _entra_bin(tmp_path: Path) -> Path:
    """A directory holding the fake ``az`` and a ``python3`` with a virtual clock."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    az = bin_dir / "az"
    az.write_text(f"#!{sys.executable} -IS\n" + FAKE_ENTRA_AZ.read_text())
    az.chmod(0o755)
    # Advance only the helper's backoff clock; CLI subprocesses and the actual
    # Bash entry point remain real. Never add test-only timing knobs to production.
    python = bin_dir / "python3"
    python.write_text(
        f"#!{sys.executable} -IS\n"
        + """
import importlib.util, os, sys, time, types
if len(sys.argv) > 1 and sys.argv[1].endswith('/entra-reconcile.py'):
    spec = importlib.util.spec_from_file_location('entra_reconcile', sys.argv[1])
    helper = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(helper)
    offset = [0.0]
    helper.time = types.SimpleNamespace(
        monotonic=lambda: time.monotonic() + offset[0],
        sleep=lambda seconds: offset.__setitem__(0, offset[0] + seconds),
    )
    sys.argv = sys.argv[1:]
    sys.exit(helper.main())
else:
    os.execv(sys.executable, [sys.executable, *sys.argv[1:]])
"""
    )
    python.chmod(0o755)
    return bin_dir


def _run_entra(
    tmp_path: Path, state: dict, env: dict[str, str] | None = None, *, bare_ids: bool = False
) -> tuple:
    """Run the Entra bootstrap against ``state``; return (result, calls, final state).

    ``state`` is persisted between runs in ``tmp_path``, so calling this twice
    re-runs the bootstrap against the directory the first run left behind. The
    scope and role ids are passed in the environment, as an operator following
    the runbook does, unless ``bare_ids`` leaves the script to resolve them.
    """
    bin_dir = _entra_bin(tmp_path)
    state_path = tmp_path / "state.json"
    state_path.write_text(json.dumps(state))
    calls_path = tmp_path / "calls.jsonl"
    calls_path.write_text("")
    ids_path = tmp_path / "ids.json"
    if not ids_path.exists():
        ids_path.write_text(json.dumps({"scope": str(uuid.uuid4()), "role": str(uuid.uuid4())}))
    ids = json.loads(ids_path.read_text())
    result = subprocess.run(
        ["bash", str(ENTRA)],
        cwd=REPO_ROOT,
        env={
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "HOME": str(tmp_path),
            "AZURE_STATE": str(state_path),
            "AZURE_CALLS": str(calls_path),
            "BFF_HOSTNAME": "bff.example.test",
            "MCP_CLIENT_REDIRECT_URI": "http://127.0.0.1/callback",
            "SAGE_PUBLIC_HOSTNAME": "sage.example.test",
            **({} if bare_ids else {"ACCESS_SCOPE_ID": ids["scope"]}),
            **({} if bare_ids else {"SAGE_READWRITE_ROLE_ID": ids["role"]}),
            **(env or {}),
        },
        capture_output=True,
        text=True,
        timeout=120,
    )
    calls = [json.loads(line) for line in calls_path.read_text().splitlines()]
    return result, calls, json.loads(state_path.read_text())


@pytest.fixture(scope="module")
def _entra_first_runs(tmp_path_factory: pytest.TempPathFactory) -> Callable[..., tuple]:
    """Each distinct bootstrap of an empty tenant, run once for the module."""

    @cache
    def run(env: tuple[tuple[str, str], ...], bare_ids: bool) -> tuple:
        home = tmp_path_factory.mktemp("first-run")
        result, calls, state = _run_entra(home, _seed_directory(), dict(env), bare_ids=bare_ids)
        return result, json.dumps([calls, state]), (home / "ids.json").read_text()

    return run


@pytest.fixture
def first_entra_run(
    tmp_path: Path, _entra_first_runs: Callable[..., tuple]
) -> Callable[..., tuple]:
    """Bootstrap an empty tenant; return (result, calls, final state).

    Stands in for ``_run_entra(tmp_path, _seed_directory(), ...)``. The run
    happens once per distinct input, and each call decodes a separate copy of
    what it recorded. The scope and role ids it was given go to ``tmp_path``, so
    a later ``_run_entra`` there passes the same ones, as an operator would.
    """

    def run(env: dict[str, str] | None = None, *, bare_ids: bool = False) -> tuple:
        result, recorded, ids = _entra_first_runs(tuple(sorted((env or {}).items())), bare_ids)
        (tmp_path / "ids.json").write_text(ids)
        calls, state = json.loads(recorded)
        return result, calls, state

    return run


def _app(state: dict, name: str) -> dict:
    matches = [a for a in state["apps"] if a["displayName"] == name]
    assert len(matches) == 1, f"expected exactly one {name} application, found {len(matches)}"
    return matches[0]


def _sp_of(state: dict, name: str) -> dict:
    app_id = _app(state, name)["appId"]
    matches = [s for s in state["sps"] if s["appId"] == app_id]
    assert len(matches) == 1, f"expected exactly one {name} service principal, found {len(matches)}"
    return matches[0]


def _group(state: dict, name: str = _GROUP) -> dict:
    matches = [g for g in state["groups"] if g["displayName"] == name]
    assert len(matches) == 1, f"expected exactly one {name} group, found {len(matches)}"
    return matches[0]


def _rest_calls(calls: list[list[str]], method: str, url_suffix: str) -> list[int]:
    """Indices of ``az rest`` calls with ``method`` whose URL ends in ``url_suffix``."""
    out = []
    for i, call in enumerate(calls):
        if call[:1] != ["rest"]:
            continue
        url = call[call.index("--url") + 1] if "--url" in call else call[call.index("--uri") + 1]
        if call[call.index("--method") + 1].upper() == method and url.endswith(url_suffix):
            out.append(i)
    return out


def _requirement_patches(calls: list[list[str]], sp_id: str) -> list[int]:
    return [
        i
        for i in _rest_calls(calls, "PATCH", f"/servicePrincipals/{sp_id}")
        if "appRoleAssignmentRequired" in calls[i][calls[i].index("--body") + 1]
    ]


def _assignment_posts(calls: list[list[str]], sp_id: str) -> list[int]:
    return _rest_calls(calls, "POST", f"/servicePrincipals/{sp_id}/appRoleAssignedTo") + (
        _rest_calls(calls, "POST", f"/servicePrincipals/{sp_id}/appRoleAssignments")
    )


def test_first_entra_run_is_one_run_in_separate_copies(
    first_entra_run: Callable[..., tuple],
) -> None:
    """Tests share one first run and cannot alter what the next one starts from.

    The directory's generated ids are equal only within a single run, so equal
    copies show that the run was not repeated.
    """
    _, calls, state = first_entra_run()
    _, *second = first_entra_run()
    assert [calls, state] == second
    unaltered = deepcopy(second)

    calls.clear()
    state["apps"][0]["appRoles"].clear()
    state["groups"].clear()

    _, *third = first_entra_run()
    assert second == unaltered
    assert third == unaltered


def test_entra_bootstrap_gates_sage_resource_on_group(
    first_entra_run: Callable[..., tuple],
) -> None:
    """The access-group gate holds at the SAGE resource itself (CAS-ADR-044).

    Gating only the two client registrations leaves every other client --
    Azure CLI, which the bootstrap pre-authorizes, or any app a user consents
    to -- able to obtain a token for the SAGE audience. A run must leave the
    SAGE service principal requiring assignment, with the access group
    assigned to the Sage.ReadWrite role (the role it declares for users). On every
    gated principal the assignment lands before the requirement, so the gate
    never engages ahead of its allowlist.
    """
    result, calls, state = first_entra_run()
    assert result.returncode == 0, result.stderr
    sage_sp = _sp_of(state, _SAGE_APP)
    group = _group(state)
    sage_role = next(
        r["id"] for r in _app(state, _SAGE_APP)["appRoles"] if r["value"] == "Sage.ReadWrite"
    )
    assert sage_sp["appRoleAssignmentRequired"] is True, (
        "the SAGE resource service principal must require app-role assignment"
    )
    assert any(
        a["resourceId"] == sage_sp["id"]
        and a["principalId"] == group["id"]
        and a["appRoleId"] == sage_role
        for a in state["assignments"]
    ), "the access group must be assigned to the SAGE resource's Sage.ReadWrite role"
    for name in (_SAGE_APP, _BFF_APP, _MCP_APP):
        sp = _sp_of(state, name)
        assert sp["appRoleAssignmentRequired"] is True, f"{name} must require assignment"
        posts, patches = _assignment_posts(calls, sp["id"]), _requirement_patches(calls, sp["id"])
        assert posts and patches, f"{name}: expected an assignment and a requirement call"
        assert max(posts) < min(patches), (
            f"{name}: the group assignment must land before assignment is required"
        )


def test_entra_bootstrap_rerun_converges(
    tmp_path: Path, first_entra_run: Callable[..., tuple]
) -> None:
    """A re-run reconciles by lookup, not by tolerating failures.

    The second run against the directory the first left behind succeeds,
    creates no further applications, service principals, groups or
    assignments, and issues no assignment POST at all -- it finds each
    assignment already present rather than retrying it and discarding the
    error.
    """
    first, _, state = first_entra_run()
    assert first.returncode == 0, first.stderr
    second, calls, rerun = _run_entra(tmp_path, state)
    assert second.returncode == 0, second.stderr
    for key in ("apps", "sps", "groups", "assignments"):
        assert len(rerun[key]) == len(state[key]), f"a re-run must not add {key}"
    posts = [i for i in _rest_calls(calls, "POST", "") if "appRoleAssign" in " ".join(calls[i])]
    assert posts == [], "a re-run must find existing assignments instead of re-posting them"


def test_entra_bootstrap_assigns_the_intended_role_beside_another(
    tmp_path: Path, first_entra_run: Callable[..., tuple]
) -> None:
    """An assignment of the group to a different role does not count as the gate.

    On a tenant where the group already holds some other role on the SAGE
    principal, the run must still assign it ``Sage.ReadWrite``: the existence
    check matches the role as well as the principal and resource.
    """
    first, _, built = first_entra_run()
    assert first.returncode == 0, first.stderr
    sage_sp = _sp_of(built, _SAGE_APP)
    sage_role = next(
        r["id"] for r in _app(built, _SAGE_APP)["appRoles"] if r["value"] == "Sage.ReadWrite"
    )
    for assignment in built["assignments"]:
        if assignment["resourceId"] == sage_sp["id"]:
            assignment["appRoleId"] = "-".join("0" * n for n in (8, 4, 4, 4, 12))
    result, _, final = _run_entra(tmp_path, built)
    assert result.returncode == 0, result.stderr
    roles = [a["appRoleId"] for a in final["assignments"] if a["resourceId"] == sage_sp["id"]]
    assert sage_role in roles, "the group must hold Sage.ReadWrite on the SAGE principal"


def test_entra_bootstrap_warns_without_application_holder(
    tmp_path: Path, first_entra_run: Callable[..., tuple]
) -> None:
    """The run reports when no application principal holds Sage.ReadWrite.

    Requiring assignment on the resource stops an application without the
    role from obtaining a token, so a tenant whose deploy identity was never
    granted gets a warning; one whose deploy identity holds the role does not.
    The warning does not fail the run, because a fresh tenant grants the
    deploy identity only after this bootstrap.
    """
    first, _, built = first_entra_run()
    assert first.returncode == 0, first.stderr
    assert "no application principal holds Sage.ReadWrite" in first.stderr

    sage_sp = _sp_of(built, _SAGE_APP)
    sage_role = next(
        r["id"] for r in _app(built, _SAGE_APP)["appRoles"] if r["value"] == "Sage.ReadWrite"
    )
    application = {
        "id": str(uuid.uuid4()),
        "principalId": str(uuid.uuid4()),
        "principalType": "ServicePrincipal",
        "resourceId": sage_sp["id"],
        "appRoleId": "-".join("0" * n for n in (8, 4, 4, 4, 12)),
    }
    built["assignments"].append(application)
    other_role, _, built = _run_entra(tmp_path, built)
    assert other_role.returncode == 0, other_role.stderr
    assert "no application principal holds Sage.ReadWrite" in other_role.stderr, (
        "an application holding some other role does not satisfy the check"
    )

    next(a for a in built["assignments"] if a["id"] == application["id"])["appRoleId"] = sage_role
    granted, _, _ = _run_entra(tmp_path, built)
    assert granted.returncode == 0, granted.stderr
    assert "no application principal holds Sage.ReadWrite" not in granted.stderr


def test_entra_bootstrap_rerun_keeps_scope_and_role_ids(
    tmp_path: Path, first_entra_run: Callable[..., tuple]
) -> None:
    """A re-run without the ids in the environment keeps the live ones.

    The registration PATCH replaces the scope and role collections, so minting
    fresh ids on a re-run would orphan the access group's Sage.ReadWrite
    assignment and every consent grant. The second run must reuse the ids the
    registration already carries, leaving the existing assignment valid.
    """
    first, _, state = first_entra_run(bare_ids=True)
    assert first.returncode == 0, first.stderr
    app = _app(state, _SAGE_APP)
    scope_id = app["api"]["oauth2PermissionScopes"][0]["id"]
    role_id = app["appRoles"][0]["id"]
    second, _, rerun = _run_entra(tmp_path, state, bare_ids=True)
    assert second.returncode == 0, second.stderr
    app = _app(rerun, _SAGE_APP)
    assert [s["id"] for s in app["api"]["oauth2PermissionScopes"]] == [scope_id]
    assert [r["id"] for r in app["appRoles"]] == [role_id]
    sage_sp = _sp_of(rerun, _SAGE_APP)
    assert [a["appRoleId"] for a in rerun["assignments"] if a["resourceId"] == sage_sp["id"]] == [
        role_id
    ], "the group's Sage.ReadWrite assignment must still name the live role"


_OLD_ROLE: Final[str] = "Sage.Reader"
_NEW_ROLE: Final[str] = "Sage.ReadWrite"


def _run_reconcile(
    tmp_path: Path, state: dict, *args: str, env: dict[str, str] | None = None
) -> tuple:
    """Run ``entra-reconcile.py`` directly; return (result, calls, final state)."""
    bin_dir = _entra_bin(tmp_path)
    state_path, calls_path = tmp_path / "state.json", tmp_path / "calls.jsonl"
    state_path.write_text(json.dumps(state))
    calls_path.write_text("")
    result = subprocess.run(
        [str(bin_dir / "python3"), str(ENTRA.with_name("entra-reconcile.py")), *args],
        env={
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "HOME": str(tmp_path),
            "AZURE_STATE": str(state_path),
            "AZURE_CALLS": str(calls_path),
            **(env or {}),
        },
        capture_output=True,
        text=True,
        timeout=120,
    )
    calls = [json.loads(line) for line in calls_path.read_text().splitlines()]
    return result, calls, json.loads(state_path.read_text())


def _run_rename(
    tmp_path: Path, state: dict, old: str, new: str, *, sp_id: str | None = None
) -> tuple:
    """Rename the SAGE application's role, as the runbook does."""
    app_id = _app(state, _SAGE_APP)["id"]
    sp_id = sp_id or _sp_of(state, _SAGE_APP)["id"]
    return _run_reconcile(tmp_path, state, "rename-role", app_id, sp_id, old, new)


def _patches(calls: list[list[str]]) -> list[dict]:
    return [
        json.loads(c[c.index("--body") + 1])
        for c in calls
        if c[:1] == ["rest"] and c[c.index("--method") + 1] == "PATCH"
    ]


@pytest.fixture
def unmigrated_tenant(first_entra_run: Callable[..., tuple]) -> dict:
    """A tenant whose SAGE role still carries the retired name.

    The group, the deploy identity and one other application hold the role, and
    the registration also declares a role the bootstrap does not own.
    """
    first, _, state = first_entra_run()
    assert first.returncode == 0, first.stderr
    app, sage_sp = _app(state, _SAGE_APP), _sp_of(state, _SAGE_APP)
    (role,) = app["appRoles"]
    role.update(
        value=_OLD_ROLE,
        displayName=_OLD_ROLE,
        description="Read across the SAGE REST and MCP surfaces.",
        origin="Application",
    )
    app["appRoles"].append(
        {
            "id": str(uuid.uuid4()),
            "value": "Other.Role",
            "displayName": "Other",
            "description": "Not owned by the bootstrap.",
            "allowedMemberTypes": ["Application"],
            "isEnabled": True,
            "origin": "Application",
        }
    )
    for _ in range(2):
        state["assignments"].append(
            {
                "id": str(uuid.uuid4()),
                "principalId": str(uuid.uuid4()),
                "principalType": "ServicePrincipal",
                "resourceId": sage_sp["id"],
                "appRoleId": role["id"],
            }
        )
    held = [a for a in state["assignments"] if a["appRoleId"] == role["id"]]
    assert len(held) == 3, "the fixture must hold all three assignments"
    return state


def test_entra_bootstrap_first_run_declares_only_the_read_write_role(
    first_entra_run: Callable[..., tuple],
) -> None:
    """A fresh tenant gets one role, named and described for what it grants."""
    result, _, state = first_entra_run()
    assert result.returncode == 0, result.stderr
    (role,) = _app(state, _SAGE_APP)["appRoles"]
    assert (role["value"], role["displayName"]) == (_NEW_ROLE, _NEW_ROLE)
    assert role["isEnabled"] is True
    for word in ("read", "write", "every vault", "maintenance"):
        assert word in role["description"].lower(), role["description"]


@pytest.mark.parametrize("both", [False, True], ids=["old-only", "both"])
def test_entra_bootstrap_stops_on_the_retired_role(
    tmp_path: Path, unmigrated_tenant: dict, both: bool
) -> None:
    """A tenant still declaring ``Sage.Reader`` is left for the rename procedure.

    Adding the new role beside the old one would strand every assignment on the
    old one, and renaming it here could issue a role the deployed backend does
    not accept yet. The run stops with the scopes, roles and assignments as
    they were, and says where the procedure is.
    """
    roles = _app(unmigrated_tenant, _SAGE_APP)["appRoles"]
    if both:
        roles.append({**roles[0], "id": str(uuid.uuid4()), "value": _NEW_ROLE})
    before = deepcopy(unmigrated_tenant)
    result, calls, final = _run_entra(tmp_path, unmigrated_tenant, bare_ids=True)
    assert result.returncode != 0
    assert _OLD_ROLE in result.stderr
    pointer = re.search(r"Follow (\S+\.md), '([^']+)'", result.stderr)
    assert pointer, "the refusal must name the runbook and its section"
    runbook, heading = pointer.groups()
    assert f"\n### {heading}\n" in (REPO_ROOT / runbook).read_text(), "the section must exist"
    was, now = _app(before, _SAGE_APP), _app(final, _SAGE_APP)
    assert (now["appRoles"], now["api"]) == (was["appRoles"], was["api"])
    assert final["assignments"] == before["assignments"]
    assert _patches(calls) == []


def test_entra_role_rename_keeps_the_id_assignments_and_other_roles(
    tmp_path: Path, unmigrated_tenant: dict
) -> None:
    """The rename changes the name and description of one role and nothing else.

    A bootstrap run afterwards converges: the same roles, the same ids and the
    same assignments, with no further application write.
    """
    unmigrated_tenant["sp_stale_roles"] = deepcopy(_app(unmigrated_tenant, _SAGE_APP)["appRoles"])
    unmigrated_tenant["sp_stale_role_reads"] = 3
    # One read before the write; after it, one that lags, then two that show the
    # new name without the other role. A wait that stops early leaves some unread.
    unsaved = unmigrated_tenant["sp_stale_roles"]
    renamed_only = [{**unsaved[0], "value": _NEW_ROLE, "displayName": _NEW_ROLE}]
    unmigrated_tenant["app_role_reads"] = [unsaved, unsaved, renamed_only, renamed_only]
    before = deepcopy(unmigrated_tenant)
    old, other = _app(before, _SAGE_APP)["appRoles"]
    result, calls, renamed = _run_rename(tmp_path, unmigrated_tenant, _OLD_ROLE, _NEW_ROLE)
    assert result.returncode == 0, result.stderr
    (body,) = _patches(calls)
    assert set(body) == {"appRoles"}, "only the role collection may be written"
    assert not any("origin" in r for r in body["appRoles"]), "origin is read-only in Graph"

    role, kept = _app(renamed, _SAGE_APP)["appRoles"]
    assert (role["id"], role["value"], role["displayName"]) == (old["id"], _NEW_ROLE, _NEW_ROLE)
    assert "write" in role["description"].lower()
    assert role["allowedMemberTypes"] == old["allowedMemberTypes"]
    assert kept == {k: v for k, v in other.items() if k != "origin"}
    assert renamed["assignments"] == before["assignments"]
    assert _app(renamed, _SAGE_APP)["api"] == _app(before, _SAGE_APP)["api"]
    assert renamed["app_role_reads"] == [], (
        "the run must read the application back until it shows the written roles"
    )
    assert renamed["sp_stale_role_reads"] == 0, (
        "the run must wait until the service principal shows the new name"
    )

    again, calls, rerun = _run_entra(tmp_path, renamed, bare_ids=True)
    assert again.returncode == 0, again.stderr
    assert _app(rerun, _SAGE_APP)["appRoles"] == _app(renamed, _SAGE_APP)["appRoles"]
    assert rerun["assignments"] == renamed["assignments"]
    app_url = f"/applications/{_app(renamed, _SAGE_APP)['id']}"
    assert _rest_calls(calls, "PATCH", app_url) == []


def test_entra_bootstrap_waits_for_the_role_name_on_the_service_principal(
    tmp_path: Path, first_entra_run: Callable[..., tuple]
) -> None:
    """The bootstrap is not done while the service principal shows another name.

    Tokens take the role's name from the service principal, so a role with the
    right id and an old name is not ready.
    """
    first, _, state = first_entra_run()
    assert first.returncode == 0, first.stderr
    (role,) = _app(state, _SAGE_APP)["appRoles"]
    state["sp_stale_roles"] = [{**role, "value": _OLD_ROLE}]
    state["sp_stale_role_reads"] = 2
    result, _, final = _run_entra(tmp_path, state)
    assert result.returncode == 0, result.stderr
    assert final["sp_stale_role_reads"] == 0


def test_entra_role_rename_reverses_and_repeats(tmp_path: Path, unmigrated_tenant: dict) -> None:
    """The same command rolls the rename back, and a repeat writes nothing."""
    old_id = _app(unmigrated_tenant, _SAGE_APP)["appRoles"][0]["id"]
    held = deepcopy(unmigrated_tenant["assignments"])
    state = unmigrated_tenant
    for old, new in ((_OLD_ROLE, _NEW_ROLE), (_NEW_ROLE, _OLD_ROLE)):
        result, calls, state = _run_rename(tmp_path, state, old, new)
        assert result.returncode == 0, result.stderr
        assert len(_patches(calls)) == 1
        role = _app(state, _SAGE_APP)["appRoles"][0]
        assert (role["id"], role["value"], role["displayName"]) == (old_id, new, new)

        repeat, calls, after = _run_rename(tmp_path, state, old, new)
        assert repeat.returncode == 0, repeat.stderr
        assert _patches(calls) == [], "a completed rename must not be written again"
        assert after == state
    assert state["assignments"] == held


@pytest.mark.parametrize("present", ["both", "neither"])
def test_entra_role_rename_refuses_an_ambiguous_registration(
    tmp_path: Path, unmigrated_tenant: dict, present: str
) -> None:
    """With both roles declared, or neither, there is no one role to rename."""
    app = _app(unmigrated_tenant, _SAGE_APP)
    if present == "both":
        app["appRoles"].append({**app["appRoles"][0], "id": str(uuid.uuid4()), "value": _NEW_ROLE})
    else:
        del app["appRoles"][0]
    before = deepcopy(unmigrated_tenant)
    result, calls, final = _run_rename(tmp_path, unmigrated_tenant, _OLD_ROLE, _NEW_ROLE)
    assert result.returncode != 0
    assert "exactly one of" in result.stderr, result.stderr
    assert _patches(calls) == []
    assert final == before


@pytest.mark.parametrize(
    ("old", "new"),
    [("Other.Role", _NEW_ROLE), (_OLD_ROLE, "Other.Name"), (_OLD_ROLE, _OLD_ROLE)],
)
def test_entra_role_rename_accepts_only_the_two_names(
    tmp_path: Path, unmigrated_tenant: dict, old: str, new: str
) -> None:
    """The command cannot rename an unrelated role or invent a new name."""
    result, calls, _ = _run_rename(tmp_path, unmigrated_tenant, old, new)
    assert result.returncode != 0
    assert "rename-role accepts only" in result.stderr, result.stderr
    assert calls == []


def test_entra_role_rename_refuses_another_applications_principal(
    tmp_path: Path, unmigrated_tenant: dict
) -> None:
    """The service principal must belong to the application being renamed."""
    wrong = _sp_of(unmigrated_tenant, _BFF_APP)["id"]
    result, calls, _ = _run_rename(tmp_path, unmigrated_tenant, _OLD_ROLE, _NEW_ROLE, sp_id=wrong)
    assert result.returncode != 0
    assert "does not belong" in result.stderr, result.stderr
    assert _patches(calls) == []


def test_entra_bootstrap_refuses_the_retired_role_id_variable(tmp_path: Path) -> None:
    """``SAGE_READER_ROLE_ID`` is an error, never silently ignored.

    An operator who still passes it expects that id to be used; ignoring it
    could mint a different one.
    """
    result, calls, final = _run_entra(
        tmp_path, _seed_directory(), {"SAGE_READER_ROLE_ID": str(uuid.uuid4())}
    )
    assert result.returncode != 0
    assert "SAGE_READER_ROLE_ID" in result.stderr
    assert "SAGE_READWRITE_ROLE_ID" in result.stderr
    assert calls == []
    assert final["apps"] == []


def test_reconcile_helper_refuses_the_retired_role_id_variable(
    tmp_path: Path, first_entra_run: Callable[..., tuple]
) -> None:
    """The runbook also calls the helper on its own, without the script's check."""
    _, _, state = first_entra_run()
    result, calls, _ = _run_reconcile(
        tmp_path,
        state,
        "resource",
        _app(state, _SAGE_APP)["id"],
        _sp_of(state, _SAGE_APP)["id"],
        str(uuid.uuid4()),
        env={"SAGE_READER_ROLE_ID": str(uuid.uuid4())},
    )
    assert result.returncode != 0
    assert "SAGE_READWRITE_ROLE_ID" in result.stderr, result.stderr
    assert calls == []


def test_entra_bootstrap_ignores_lookalike_display_names(tmp_path: Path) -> None:
    """Directory objects are selected by exact display name.

    A prefix match would pick ``sage-resource-server-old`` or
    ``cas-sage-users-legacy`` on a tenant that holds them; the run must leave
    such look-alikes untouched and act only on the exactly-named objects.
    """
    state = _seed_directory()
    lookalike_app = {
        "appId": str(uuid.uuid4()),
        "id": str(uuid.uuid4()),
        "displayName": f"{_SAGE_APP}-old",
        "identifierUris": [],
        "api": {},
        "appRoles": [],
    }
    lookalike_group = {"id": str(uuid.uuid4()), "displayName": f"{_GROUP}-legacy"}
    state["apps"].append(lookalike_app)
    state["groups"].append(lookalike_group)
    before = dict(lookalike_app)

    result, calls, final = _run_entra(tmp_path, state)
    assert result.returncode == 0, result.stderr
    after = next(a for a in final["apps"] if a["id"] == lookalike_app["id"])
    assert after == before, "the look-alike application must not be modified"
    assert not any(a["principalId"] == lookalike_group["id"] for a in final["assignments"]), (
        "the look-alike group must not be assigned to anything"
    )
    _app(final, _SAGE_APP)
    group = _group(final)
    assert any(a["principalId"] == group["id"] for a in final["assignments"])


def test_entra_bootstrap_refuses_duplicate_exact_names(tmp_path: Path) -> None:
    """Two objects with the same exact name stop the run before any gate write.

    Picking either one could gate SAGE on the wrong group, so the run exits
    non-zero, names the ambiguity, and records no assignment or
    assignment-requirement call.
    """
    state = _seed_directory()
    state["groups"] += [
        {"id": str(uuid.uuid4()), "displayName": _GROUP},
        {"id": str(uuid.uuid4()), "displayName": _GROUP},
    ]
    result, calls, _ = _run_entra(tmp_path, state)
    assert result.returncode != 0, "duplicate exact-name groups must stop the run"
    assert _GROUP in result.stderr and "exactly one" in result.stderr, result.stderr
    gate_calls = [c for c in calls if c[:1] == ["rest"] and ("appRoleAssign" in " ".join(c))]
    assert gate_calls == [], f"no gate write may happen on an ambiguous lookup: {gate_calls}"


def test_entra_bootstrap_rejects_quoted_group_name(tmp_path: Path) -> None:
    """A group name carrying a single quote is refused before any lookup uses it.

    The name is spliced into a quoted OData ``eq`` literal, so a quote would end
    the literal and let the rest of the value rewrite the filter -- for example
    selecting a different, existing group. The run stops before any group
    lookup and before any gate write.
    """
    state = _seed_directory()
    other = {"id": str(uuid.uuid4()), "displayName": "other-group"}
    state["groups"].append(other)
    result, calls, _ = _run_entra(
        tmp_path,
        state,
        env={"PROVISIONING_GROUP_NAME": "missing' or displayName eq 'other-group"},
    )
    assert result.returncode != 0, "a quoted group name must stop the run"
    assert "single quote" in result.stderr, result.stderr
    assert not [c for c in calls if c[:3] == ["ad", "group", "list"]], (
        "the quoted name must never reach a group lookup"
    )
    assert not [c for c in calls if "appRoleAssign" in " ".join(c)]


def test_entra_bootstrap_stops_on_unexpected_error(
    tmp_path: Path, first_entra_run: Callable[..., tuple]
) -> None:
    """An assignment failure aborts the run; it is never swallowed.

    The BFF's group assignment is refused with an authorization error. The run
    must exit non-zero and must not go on to require assignment on that
    principal, since the gate's allowlist was never written.
    """
    # Build a converged tenant, then withdraw the BFF's gate and refuse its
    # re-assignment, so the re-run reaches that write and is denied there.
    first, _, built = first_entra_run()
    assert first.returncode == 0, first.stderr
    bff_sp = _sp_of(built, _BFF_APP)
    built["assignments"] = [a for a in built["assignments"] if a["resourceId"] != bff_sp["id"]]
    bff_sp["appRoleAssignmentRequired"] = False
    built["faults"] = [
        {
            "contains": ["POST", f"/servicePrincipals/{bff_sp['id']}/appRoleAssign"],
            "message": "Authorization_RequestDenied: Insufficient privileges.",
            "code": 1,
        }
    ]
    result, calls, final = _run_entra(tmp_path, built)
    assert result.returncode != 0, "a refused assignment must fail the run"
    assert _sp_of(final, _BFF_APP)["appRoleAssignmentRequired"] is False
    assert _requirement_patches(calls, bff_sp["id"]) == [], (
        "assignment must not be required after its allowlist write failed"
    )


def test_entra_bootstrap_stops_when_a_lookup_fails(
    tmp_path: Path, first_entra_run: Callable[..., tuple]
) -> None:
    """A failed lookup stops the run; it never reads as "not found".

    On a converged tenant the lookup for the BFF registration fails. Treating
    the empty output as absence would create a second ``cas-bff``; the run must
    exit non-zero instead and leave the directory's applications unchanged.
    """
    first, _, built = first_entra_run()
    assert first.returncode == 0, first.stderr
    built["faults"] = [
        {
            "contains": ["ad", "app", "list", "displayName eq 'cas-bff'"],
            "message": "Service unavailable.",
            "code": 1,
        }
    ]
    result, _, final = _run_entra(tmp_path, built)
    assert result.returncode != 0, "a failed lookup must fail the run"
    assert [a["displayName"] for a in final["apps"]] == [a["displayName"] for a in built["apps"]], (
        "a failed lookup must not lead to creating the application again"
    )


def test_entra_bootstrap_sage_access_is_admin_consent_only(
    first_entra_run: Callable[..., tuple],
) -> None:
    """``Sage.Access`` is admin-consent-only.

    Every supported client is either admin-consented (the BFF and the public
    MCP client) or pre-authorized (Azure CLI), so none needs a user to consent.
    A user-consentable scope would let any member grant an arbitrary app
    delegated SAGE access.
    """
    result, _, state = first_entra_run()
    assert result.returncode == 0, result.stderr
    scopes = _app(state, _SAGE_APP)["api"]["oauth2PermissionScopes"]
    access = [s for s in scopes if s["value"] == "Sage.Access"]
    assert len(access) == 1 and access[0]["type"] == "Admin", access


_LOOPBACK: Final[str] = "http://localhost/callback"
_BFF_CALLBACK: Final[str] = "https://bff.example.test/app/auth/callback"


def _redirects(state: dict, name: str, platform: str) -> list[str]:
    return _app(state, name)[platform]["redirectUris"]


def test_entra_script_default_callback_path_matches_the_bff() -> None:
    """The bootstrap's default ``AUTH_CALLBACK_PATH`` is the path the BFF serves.

    The BFF's OIDC callback route is ``CALLBACK_PATH`` in its auth config. A
    default that differs registers a callback the BFF never answers, and since
    a re-run keeps every live redirect URI, a wrong one would accumulate
    beside the right one rather than replace it.
    """
    from app.backend.auth.config import CALLBACK_PATH

    match = re.search(
        r'^AUTH_CALLBACK_PATH="\$\{AUTH_CALLBACK_PATH:-([^}]*)\}"$', _text(ENTRA), re.M
    )
    assert match, "entra script must default AUTH_CALLBACK_PATH"
    assert "/" + match.group(1) == CALLBACK_PATH, (
        f"the default {match.group(1)!r} must be the BFF's CALLBACK_PATH {CALLBACK_PATH!r} "
        "without its leading slash"
    )


def test_entra_bootstrap_first_run_registers_exact_redirect_set(
    first_entra_run: Callable[..., tuple],
) -> None:
    """On an empty tenant each client receives exactly the redirect URIs it requires.

    The public MCP client gets its configured redirect and the
    ``http://localhost/callback`` loopback; the BFF gets its single OIDC
    callback. Nothing else is registered on either platform.
    """
    result, _, state = first_entra_run()
    assert result.returncode == 0, result.stderr
    assert _redirects(state, _MCP_APP, "publicClient") == ["http://127.0.0.1/callback", _LOOPBACK]
    assert _redirects(state, _MCP_APP, "web") == [], "the MCP client must stay a public client"
    assert _redirects(state, _BFF_APP, "web") == [_BFF_CALLBACK]
    assert _redirects(state, _BFF_APP, "publicClient") == []


def test_entra_bootstrap_rerun_keeps_existing_redirect_uris(
    tmp_path: Path, first_entra_run: Callable[..., tuple]
) -> None:
    """A re-run adds the required redirect URIs and removes none.

    The redirect-URI flags replace their whole collection, so a re-run that
    wrote only the required set would delete every URI a client registered
    later -- such as the per-port loopbacks a desktop MCP client adds. The
    re-run must keep those, keep the required URIs, and list none twice.
    """
    first, _, built = first_entra_run()
    assert first.returncode == 0, first.stderr
    extra_mcp = [
        "http://127.0.0.1:53682/callback/first",
        "http://127.0.0.1:61017/callback/second",
    ]
    extra_bff = "https://bff-old.example.test/app/auth/callback"
    _app(built, _MCP_APP)["publicClient"]["redirectUris"] += extra_mcp
    _app(built, _BFF_APP)["web"]["redirectUris"].append(extra_bff)
    result, _, rerun = _run_entra(tmp_path, built)
    assert result.returncode == 0, result.stderr
    mcp = _redirects(rerun, _MCP_APP, "publicClient")
    assert mcp == ["http://127.0.0.1/callback", _LOOPBACK, *extra_mcp], mcp
    bff = _redirects(rerun, _BFF_APP, "web")
    assert bff == [_BFF_CALLBACK, extra_bff], bff


def test_entra_bootstrap_rerun_restores_a_missing_required_redirect(
    tmp_path: Path, first_entra_run: Callable[..., tuple]
) -> None:
    """A re-run adds back a required redirect URI that is missing, beside the extras."""
    first, _, built = first_entra_run()
    assert first.returncode == 0, first.stderr
    extra = "http://127.0.0.1:53682/callback/first"
    _app(built, _MCP_APP)["publicClient"]["redirectUris"] = [extra]
    result, _, rerun = _run_entra(tmp_path, built)
    assert result.returncode == 0, result.stderr
    assert _redirects(rerun, _MCP_APP, "publicClient") == [
        extra,
        "http://127.0.0.1/callback",
        _LOOPBACK,
    ]


def test_entra_bootstrap_splits_comma_separated_mcp_redirects(tmp_path: Path) -> None:
    """A comma-separated ``MCP_CLIENT_REDIRECT_URI`` registers one entry per URI.

    Whitespace around each entry is trimmed, and a URI repeated in the list,
    or equal to the loopback the script adds itself, is registered once.
    """
    result, _, state = _run_entra(
        tmp_path,
        _seed_directory(),
        {
            "MCP_CLIENT_REDIRECT_URI": (
                "https://claude.ai/api/mcp/auth_callback, http://127.0.0.1/callback,"
                f"{_LOOPBACK},https://claude.ai/api/mcp/auth_callback"
            )
        },
    )
    assert result.returncode == 0, result.stderr
    assert _redirects(state, _MCP_APP, "publicClient") == [
        "https://claude.ai/api/mcp/auth_callback",
        "http://127.0.0.1/callback",
        _LOOPBACK,
    ]


def test_entra_bootstrap_rejects_empty_mcp_redirect_entry(tmp_path: Path) -> None:
    """An empty entry in ``MCP_CLIENT_REDIRECT_URI`` stops the run before any az call.

    A doubled or trailing comma is a typo, not a request to register an empty
    URI, and a multi-line value would otherwise be cut at its first newline;
    the run refuses both before it calls the directory at all.
    """
    for value in (
        "http://127.0.0.1/callback,,https://claude.ai/api/mcp/auth_callback",
        "a, ",
        "http://127.0.0.1/callback\nhttps://claude.ai/api/mcp/auth_callback",
    ):
        result, calls, final = _run_entra(
            tmp_path, _seed_directory(), {"MCP_CLIENT_REDIRECT_URI": value}
        )
        assert result.returncode != 0, f"{value!r} must be refused"
        assert "MCP_CLIENT_REDIRECT_URI" in result.stderr, result.stderr
        assert calls == [], f"{value!r}: no az call may happen"
        assert final["apps"] == []


def test_entra_bootstrap_stops_when_redirect_read_fails(
    tmp_path: Path, first_entra_run: Callable[..., tuple]
) -> None:
    """A failed read of the live redirect set stops the run; it never reads as empty.

    Reading the set as empty would write back the required URIs alone and
    delete every other one -- the loss the merge exists to prevent.
    """
    first, _, built = first_entra_run()
    assert first.returncode == 0, first.stderr
    extra = "http://127.0.0.1:53682/callback/first"
    _app(built, _MCP_APP)["publicClient"]["redirectUris"].append(extra)
    built["faults"] = [
        {
            "contains": ["ad", "app", "show", "--query publicClient"],
            "message": "Service unavailable.",
            "code": 1,
        }
    ]
    result, calls, final = _run_entra(tmp_path, built)
    assert result.returncode != 0, "a failed redirect read must fail the run"
    assert extra in _redirects(final, _MCP_APP, "publicClient")
    assert not _public_client_writes(calls), (
        "the public-client set must not be written after its read failed"
    )


def _public_client_writes(calls: list[list[str]]) -> list[list[str]]:
    return [
        c
        for c in calls
        if c[:3] == ["ad", "app", "update"] and "--public-client-redirect-uris" in c
    ]


@pytest.mark.parametrize(
    "platform",
    [None, {}, {"redirectUris": None}, {"redirectUris": "http://127.0.0.1/callback"}],
    ids=["absent", "no-redirect-uris", "null-list", "not-a-list"],
)
def test_entra_bootstrap_refuses_an_unreadable_redirect_platform(
    tmp_path: Path, first_entra_run: Callable[..., tuple], platform: dict | None
) -> None:
    """A read that yields no redirect-URI list stops the run; it never reads as empty.

    The read itself succeeds here, so only the shape of what it returns can
    tell an empty platform from a field the query did not find. A query path
    that matches nothing exits 0 with no output, and writing the required set
    back over it would delete every live URI.
    """
    first, _, built = first_entra_run()
    assert first.returncode == 0, first.stderr
    app = _app(built, _MCP_APP)
    if platform is None:
        del app["publicClient"]
    else:
        app["publicClient"] = platform
    result, calls, _ = _run_entra(tmp_path, built)
    assert result.returncode != 0, "an unreadable redirect platform must fail the run"
    assert "refusing to overwrite" in result.stderr, result.stderr
    assert not _public_client_writes(calls), "the public-client set must not be written"


def test_kv_secrets_script_reads_secrets_from_env_not_args() -> None:
    """Secret material comes from the environment, is ``unset`` after use, and
    reaches the CLI through a file, never as a command-line argument: no secret
    is passed with ``--value``, and the bundle password only as ``@<file>``.
    The executed tests below observe the argument vectors themselves.
    """
    text = _text(KEY_VAULT)
    assert not re.search(r"--value\b", text), "secrets must not be passed with --value"
    passwords = re.findall(r"--password\s+(\S+)", text)
    assert passwords, "the certificate import must take its password"
    for token in passwords:
        assert token.startswith('"@'), f"the bundle password must be passed as @<file>: {token!r}"
    assert not re.search(r"-passin\s+\"?pass:", text), (
        "OpenSSL must not read the password from argv"
    )
    # Anchor on the unset statements, not the prose that describes them.
    unset_stmts = [line for line in text.splitlines() if line.lstrip().startswith("unset ")]
    assert unset_stmts, "secret env vars must be unset after use"


def test_kv_secrets_script_loads_the_three_artifacts() -> None:
    """The loader sets the secrets, generates the ingress key, and imports the
    wildcard certificate, under the fixed names the Key Vault module's outputs
    pin.
    """
    text = _text(KEY_VAULT)
    for name in ("anthropic-api-key", "bff-client-secret", "sage-ingress-key"):
        assert re.search(rf"^\s*set_secret {name} ", text, re.MULTILINE), f"loader must set {name}"
    assert "wildcard-tls" in text, "loader must import the wildcard-tls certificate"
    assert "keyvault certificate import" in text, "loader must use certificate import"
    assert "keyvault secret set" in text, "the secrets must be set through the CLI"


def test_kv_secrets_script_rejects_leaf_only_pfx() -> None:
    """The loader verifies the wildcard PFX carries a full chain (leaf +
    intermediate) BEFORE importing it. Azure Container Apps serves the bound
    environment certificate's PFX bytes verbatim, so a leaf-only bundle makes the
    BFF custom domain fail strict TLS clients (curl error 60) while APIM masks it
    for SAGE by rebuilding the chain -- the loader must refuse it rather than ship
    an endpoint that silently fails verification.
    """
    text = _text(KEY_VAULT)
    # Anchor on the actual guard command lines, never a prose comment: the PFX is
    # read with `openssl pkcs12 -nokeys`, the embedded certs are counted, and a
    # bundle with fewer than two certificates aborts the load.
    assert "openssl pkcs12" in text and "-nokeys" in text, (
        "loader must inspect the PFX chain with `openssl pkcs12 -nokeys`"
    )
    assert "BEGIN CERTIFICATE" in text, "loader must count the certificates in the PFX"
    assert re.search(r"-lt\s+2", text), (
        "loader must require >= 2 certificates (leaf + intermediate) before importing"
    )
    assert re.search(r"\bexit\s+1\b", text), "the leaf-only guard must fail the load (exit 1)"
    # Fail closed: the chain guard must run BEFORE the certificate import.
    assert text.index("openssl pkcs12") < text.index("keyvault certificate import"), (
        "the full-chain guard must precede the certificate import"
    )


def test_vault_seed_script_grants_and_seeds() -> None:
    """The vault-seed script grants the site-scoped Microsoft Graph permission
    for the document library and uploads nothing (CAS-ADR-043).
    """
    text = _text(VAULT_SEED)
    assert "Sites.Selected" in text, "seed script must assign the Sites.Selected app role"
    assert "appRoleAssignments" in text, "seed script must POST the app-role assignment"
    assert "/permissions" in text, "seed script must grant the per-site write permission"
    assert not re.search(r"^\s*az rest --method PUT\b", text, re.MULTILINE)
    for line in text.splitlines():
        if any(flag in line for flag in ("--uri", "--body", "--method")):
            assert ":/content" not in line
            assert "--method PUT" not in line
            assert "deploy/test-vault/vault_config.yaml" not in line
    assert not _GUID_RE.search(text), "seed script hardcodes a GUID; resolve site/drive at run time"


def test_vault_seed_script_is_idempotent() -> None:
    """Each grant is looked up before posting so a repeat run is idempotent.

    A ``|| true`` guard would make a refused grant indistinguishable from one
    already in place; the executed tests below hold the behaviour, this one
    holds the shape: every POST is preceded by a GET of the collection it writes.
    """
    text = _text(VAULT_SEED)
    assert "|| true" not in text, "seed script must not tolerate a failed call with `|| true`"
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if "--method POST" not in line:
            continue
        target = next(
            (
                found
                for j in range(i, min(i + 3, len(lines)))
                if (found := re.search(r"/v1\.0/(\S+?)\"", lines[j])) is not None
            ),
            None,
        )
        assert target is not None, f"POST at line {i + 1} has no --uri"
        collection = target.group(1)
        assert any(
            "--method GET" in lines[k] and collection in "\n".join(lines[k : k + 3])
            for k in range(i)
        ), f"POST to {collection} must be preceded by a GET of the same collection"


def test_dns_script_emits_all_three_records() -> None:
    """The DNS emitter prints the two CNAMEs and the domain-verification TXT —
    dropping the ``asuid`` TXT would silently break ownership proof.
    """
    # Anchor on the echo statements that actually emit records, not the header
    # comment that describes them.
    echoed = "\n".join(
        line.strip().lower() for line in _text(DNS).splitlines() if line.lstrip().startswith("echo")
    )
    assert "cname" in echoed, "DNS script must echo CNAME records"
    assert "txt" in echoed, "DNS script must echo the verification TXT record"
    assert "asuid" in echoed, "DNS script must echo the asuid domain-ownership TXT"


def test_dns_script_is_provider_agnostic() -> None:
    """The emitter calls no DNS-provider API: it computes records for the
    operator to publish in whatever provider the tenant uses.
    """
    lowered = _text(DNS).lower()
    for token in _DNS_PROVIDER_TOKENS:
        assert not re.search(token, lowered), (
            f"DNS script must not call a DNS-provider API (matched {token!r})"
        )


def test_dns_script_resolves_coordinates_at_runtime() -> None:
    """Hostnames come from deployment outputs, not literals — so the emitter
    carries no tenant FQDN or GUID of its own.
    """
    text = _text(DNS)
    assert ("az deployment sub show" in text) or ("az containerapp show" in text), (
        "DNS script must resolve hosts from deployment outputs"
    )
    assert not _GUID_RE.search(text), "DNS script hardcodes a GUID"


def test_staged_ordering_doc_sequences_the_bringup() -> None:
    """The staged-ordering doc references the four scripts in bring-up order and
    names the terminal preflight stage — making the staged ordering explicit
    rather than discovered by repeated re-runs.
    """
    assert STAGES_DOC.is_file(), "docs/process/cloud-deploy-stages.md missing"
    text = STAGES_DOC.read_text(encoding="utf-8")
    refs = []
    for script in (ENTRA, KEY_VAULT, VAULT_SEED, DNS):
        rel = f"deploy/bootstrap/{script.name}"
        assert rel in text, f"staged-ordering doc must reference {rel}"
        refs.append(text.index(rel))
    assert refs == sorted(refs), (
        "scripts must appear in bring-up stage order: entra, key-vault, vault-seed, dns"
    )
    assert "preflight" in text.lower(), "staged-ordering doc must name the preflight stage"


def test_runbooks_point_to_their_scripts() -> None:
    """Each runbook points to its codified script — the script is the executable
    substance, the runbook documents it (Cloud Deployment Discipline, Principle 3).
    """
    for runbook, script in _RUNBOOK_TO_SCRIPT.items():
        text = (PROCESS_DIR / runbook).read_text(encoding="utf-8")
        assert f"deploy/bootstrap/{script}" in text, (
            f"{runbook} must point to its codified script deploy/bootstrap/{script}"
        )


def test_key_vault_runbook_points_to_the_expiry_notice_script() -> None:
    """The certificate runbook also documents the expiry notice, whose
    executable substance is its own script, runnable without a re-import."""
    text = (PROCESS_DIR / "key-vault-secrets.md").read_text(encoding="utf-8")
    assert f"deploy/bootstrap/{EXPIRY_NOTICE.name}" in text


# --- Executed vault-source seed -----------------------------------------------
#
# The seed script runs, under every available bash, against the same stateful
# stand-in for the Azure CLI, here modelling the SAGE managed identity, Microsoft
# Graph's service principal and one SharePoint site with its document library.
# Assertions read the final tenant state and the recorded calls.

_SEED_RG: Final[str] = "rg-seed-test"
_SEED_IDENTITY: Final[str] = "id-sage-seed-test"
_SEED_HOST: Final[str] = "contoso.sharepoint.com"
_SEED_SITE_PATH: Final[str] = "/sites/cas-vaults"
_SEED_LIBRARY: Final[str] = "Documents"


SEED_BASHES = pytest.mark.parametrize("bash", _BASH_BIN_PARAMS)


def _graph_sp(name: str = "Microsoft Graph") -> dict:
    return {
        "id": str(uuid.uuid4()),
        "appId": str(uuid.uuid4()),
        "displayName": name,
        "appRoleAssignmentRequired": False,
        "appRoles": [
            {"id": str(uuid.uuid4()), "value": "Sites.Read.All"},
            {"id": str(uuid.uuid4()), "value": "Sites.Selected"},
        ],
    }


def _seed_tenant() -> dict:
    """A tenant holding the SAGE identity, Microsoft Graph and one SharePoint site."""
    client_id = str(uuid.uuid4())
    sage_sp = {
        "id": str(uuid.uuid4()),
        "appId": client_id,
        "displayName": _SEED_IDENTITY,
        "appRoleAssignmentRequired": False,
    }
    return {
        "apps": [],
        "sps": [sage_sp, _graph_sp()],
        "groups": [],
        "assignments": [],
        "identities": [
            {
                "name": _SEED_IDENTITY,
                "resourceGroup": _SEED_RG,
                "clientId": client_id,
                "principalId": sage_sp["id"],
            }
        ],
        "sites": [
            {
                "id": f"{_SEED_HOST},{uuid.uuid4()},{uuid.uuid4()}",
                "hostname": _SEED_HOST,
                "path": _SEED_SITE_PATH,
                "drives": [
                    {"id": f"b!{uuid.uuid4().hex}", "name": "Site Assets"},
                    {"id": f"b!{uuid.uuid4().hex}", "name": _SEED_LIBRARY},
                ],
                "permissions": [],
            }
        ],
        "uploads": [],
        "faults": [],
    }


def _sites_token(scopes: str = "Sites.FullControl.All") -> str:
    """An unsigned stand-in for a delegated Graph token carrying ``scopes``.

    It verifies nothing; the seed and the fake ``az`` read only its ``scp`` claim.
    """

    def segment(obj: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip("=")

    return f"{segment({'alg': 'none'})}.{segment({'scp': scopes})}.unsigned"


def _run_seed(
    tmp_path: Path, state: dict, bash: str = "bash", sites_token: str | None = None
) -> tuple:
    """Run the seed script against ``state``; return (result, calls, final state).

    ``state`` persists in ``tmp_path`` between runs, so a second call re-runs the
    script against the tenant the first left behind. The operator-supplied
    ``GRAPH_SITES_TOKEN`` defaults to one carrying ``Sites.FullControl.All``,
    so no run signs in.
    """
    if sites_token is None:
        sites_token = _sites_token()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    az = bin_dir / "az"
    az.write_text(f"#!{sys.executable} -IS\n" + FAKE_ENTRA_AZ.read_text())
    az.chmod(0o755)
    state_path = tmp_path / "state.json"
    state_path.write_text(json.dumps(state))
    calls_path = tmp_path / "calls.jsonl"
    calls_path.write_text("")
    result = subprocess.run(
        [bash, str(VAULT_SEED)],
        cwd=REPO_ROOT,
        env={
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "HOME": str(tmp_path),
            "AZURE_STATE": str(state_path),
            "AZURE_CALLS": str(calls_path),
            "RG": _SEED_RG,
            "SAGE_IDENTITY_NAME": _SEED_IDENTITY,
            "SITE_HOSTNAME": _SEED_HOST,
            "SITE_PATH": _SEED_SITE_PATH,
            "LIBRARY_NAME": _SEED_LIBRARY,
            "GRAPH_SITES_TOKEN": sites_token,
        },
        capture_output=True,
        text=True,
        timeout=120,
    )
    calls = [json.loads(line) for line in calls_path.read_text().splitlines()]
    return result, calls, json.loads(state_path.read_text())


def _sage_identity(state: dict) -> dict:
    return state["identities"][0]


def _real_graph(state: dict) -> dict:
    matches = [s for s in state["sps"] if s["displayName"] == "Microsoft Graph"]
    assert len(matches) == 1
    return matches[0]


def _sites_selected(sp: dict) -> str:
    return next(r["id"] for r in sp["appRoles"] if r["value"] == "Sites.Selected")


def _grant_posts(calls: list[list[str]]) -> list[int]:
    return [i for i, c in enumerate(calls) if c[:1] == ["rest"] and "POST" in c]


def _write_grants(state: dict) -> list[dict]:
    client_id = _sage_identity(state)["clientId"]
    return [
        p
        for p in state["sites"][0]["permissions"]
        if "write" in p.get("roles", [])
        and any(
            g.get("application", {}).get("id") == client_id
            for g in p.get("grantedToIdentitiesV2", [])
        )
    ]


@SEED_BASHES
def test_vault_seed_converges_on_a_fresh_tenant(tmp_path: Path, bash: str) -> None:
    """A first run grants Sites.Selected on Graph, grants write on the one site,
    and emits the site and drive coordinates without uploading a config.
    """
    state = _seed_tenant()
    result, _, final = _run_seed(tmp_path, state, bash)
    assert result.returncode == 0, result.stderr
    graph = _real_graph(final)
    identity = _sage_identity(final)
    assert [(a["principalId"], a["resourceId"], a["appRoleId"]) for a in final["assignments"]] == [
        (identity["principalId"], graph["id"], _sites_selected(graph))
    ]
    assert len(_write_grants(final)) == 1
    site = final["sites"][0]
    library = next(d for d in site["drives"] if d["name"] == _SEED_LIBRARY)
    assert final["uploads"] == []
    assert f"param sharepointSiteId = '{site['id']}'" in result.stdout
    assert f"param sharepointDriveId = '{library['id']}'" in result.stdout


@SEED_BASHES
def test_vault_seed_grants_write_despite_other_site_grants(tmp_path: Path, bash: str) -> None:
    """Only a write grant to the SAGE identity counts as already in place.

    The site already grants write to another application and read to the SAGE
    identity; neither satisfies the check, so the write grant is still posted.
    It also holds a grant carrying neither an identity list nor roles, which
    the check must step over rather than fail on.
    """
    state = _seed_tenant()
    client_id = _sage_identity(state)["clientId"]

    def grant(app_id: str, role: str) -> dict:
        who = [{"application": {"id": app_id, "displayName": "app"}}]
        return {
            "id": str(uuid.uuid4()),
            "roles": [role],
            "grantedToIdentities": who,
            "grantedToIdentitiesV2": who,
        }

    state["sites"][0]["permissions"] = [
        grant(str(uuid.uuid4()), "write"),
        grant(client_id, "read"),
        {"id": str(uuid.uuid4())},
    ]
    result, _, final = _run_seed(tmp_path, state, bash)
    assert result.returncode == 0, result.stderr
    assert len(_write_grants(final)) == 1


@SEED_BASHES
def test_vault_seed_ignores_a_look_alike_graph_principal(tmp_path: Path, bash: str) -> None:
    """A principal whose name merely starts with "Microsoft Graph" is never
    selected. It is listed first, so a prefix match taking the first hit would
    grant its role instead of Graph's.
    """
    state = _seed_tenant()
    state["sps"].insert(0, _graph_sp("Microsoft Graph Connector Agent"))
    result, _, final = _run_seed(tmp_path, state, bash)
    assert result.returncode == 0, result.stderr
    graph = _real_graph(final)
    assert [(a["resourceId"], a["appRoleId"]) for a in final["assignments"]] == [
        (graph["id"], _sites_selected(graph))
    ]


@SEED_BASHES
def test_vault_seed_stops_on_duplicate_graph_principals(tmp_path: Path, bash: str) -> None:
    """Two principals named exactly "Microsoft Graph" stop the run before any
    grant: the script cannot tell which one to grant against.
    """
    state = _seed_tenant()
    state["sps"].append(_graph_sp())
    result, calls, final = _run_seed(tmp_path, state, bash)
    assert result.returncode != 0, "duplicate Graph principals must stop the run"
    assert "exactly one" in result.stderr, result.stderr
    assert _grant_posts(calls) == []
    assert final["uploads"] == []


@pytest.mark.parametrize(
    ("label", "mutate"),
    [
        ("no identity principal", lambda s: s["sps"].pop(0)),
        ("no Sites.Selected role", lambda s: s["sps"][1]["appRoles"].pop()),
        ("no document library", lambda s: s["sites"][0]["drives"].pop()),
    ],
)
@SEED_BASHES
def test_vault_seed_stops_when_a_lookup_resolves_empty(
    tmp_path: Path, bash: str, label: str, mutate: object
) -> None:
    """A lookup that finds nothing stops the run instead of posting an empty id."""
    state = _seed_tenant()
    mutate(state)  # type: ignore[operator]
    result, calls, final = _run_seed(tmp_path, state, bash)
    assert result.returncode != 0, f"{label} must stop the run"
    assert "ERROR" in result.stderr, result.stderr
    assert _grant_posts(calls) == []
    assert final["uploads"] == []


@pytest.mark.parametrize(
    "contains",
    [
        ["ad", "sp", "list", "appId eq"],
        ["ad", "sp", "list", "displayName eq 'Microsoft Graph'"],
        ["rest", "GET", "/appRoleAssignments"],
        ["rest", "GET", "/permissions"],
    ],
)
@SEED_BASHES
def test_vault_seed_stops_when_a_lookup_fails(
    tmp_path: Path, bash: str, contains: list[str]
) -> None:
    """A failed lookup inside a command substitution stops the run; it never
    reads as "absent" and goes on to post a grant or seed the vault.
    """
    state = _seed_tenant()
    state["faults"] = [{"contains": contains, "message": "Service unavailable.", "code": 1}]
    result, calls, final = _run_seed(tmp_path, state, bash)
    assert result.returncode != 0, f"a failed {contains} lookup must stop the run"
    failed = next(i for i, c in enumerate(calls) if all(t in " ".join(c) for t in contains))
    assert failed == len(calls) - 1, "nothing may run after the failed lookup"
    assert final["uploads"] == []


@pytest.mark.parametrize("grant", ["/appRoleAssignments", "/permissions"])
@SEED_BASHES
def test_vault_seed_stops_when_a_grant_is_refused(tmp_path: Path, bash: str, grant: str) -> None:
    """A refused grant fails the run before the vault is seeded."""
    state = _seed_tenant()
    state["faults"] = [
        {
            "contains": ["rest", "POST", grant],
            "message": "Authorization_RequestDenied: Insufficient privileges.",
            "code": 1,
        }
    ]
    result, _, final = _run_seed(tmp_path, state, bash)
    assert result.returncode != 0, f"a refused {grant} grant must fail the run"
    assert final["uploads"] == []


@SEED_BASHES
def test_vault_seed_rerun_is_idempotent(tmp_path: Path, bash: str) -> None:
    """A re-run against a converged tenant succeeds without posting either grant."""
    first, _, built = _run_seed(tmp_path, _seed_tenant(), bash)
    assert first.returncode == 0, first.stderr
    result, calls, final = _run_seed(tmp_path, built, bash)
    assert result.returncode == 0, result.stderr
    assert _grant_posts(calls) == [], "a converged tenant must not be granted again"
    assert final["assignments"] == built["assignments"]
    assert final["sites"][0]["permissions"] == built["sites"][0]["permissions"]
    assert final["uploads"] == []


def _site_calls(calls: list[list[str]]) -> list[list[str]]:
    """Identify site permission and drive-content calls for token checks."""
    return [c for c in calls if any("/permissions" in a or ":/content" in a for a in c)]


def _auth_header(call: list[str]) -> str | None:
    if "--headers" not in call:
        return None
    for item in call[call.index("--headers") + 1 :]:
        if item.startswith("--"):
            break
        if item.startswith("Authorization="):
            return item
    return None


@pytest.mark.parametrize(
    "token",
    [None, "Sites.ReadWrite.All Files.ReadWrite.All", "Sites.FullControl.All"],
)
@pytest.mark.parametrize("call", ["permissions", "upload"])
def test_fake_graph_refuses_site_calls_without_full_control(
    tmp_path: Path, token: str | None, call: str
) -> None:
    """The stand-in ``az`` refuses a site-permission or upload call unless its
    ``Authorization`` header, read from a file as the real CLI expands it,
    carries Sites.FullControl.All; the seed's token tests lean on that refusal.
    """
    state = _seed_tenant()
    site = state["sites"][0]
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    az = bin_dir / "az"
    az.write_text(f"#!{sys.executable} -IS\n" + FAKE_ENTRA_AZ.read_text())
    az.chmod(0o755)
    state_path = tmp_path / "state.json"
    state_path.write_text(json.dumps(state))
    seed = tmp_path / "seed.yaml"
    seed.write_text("vault: {}\n")
    if call == "permissions":
        args = [
            "--method",
            "GET",
            "--uri",
            f"https://graph.microsoft.com/v1.0/sites/{site['id']}/permissions",
        ]
    else:
        drive = site["drives"][0]["id"]
        args = [
            "--method",
            "PUT",
            "--uri",
            f"https://graph.microsoft.com/v1.0/drives/{drive}/root:/x/vault_config.yaml:/content",
            "--body",
            f"@{seed}",
        ]
    if token is not None:
        auth = tmp_path / "auth"
        auth.write_text(f"Bearer {_sites_token(token)}")
        args += ["--headers", f"Authorization=@{auth}"]
    result = subprocess.run(
        [str(az), "rest", *args],
        env={"AZURE_STATE": str(state_path), "AZURE_CALLS": str(tmp_path / "calls.jsonl")},
        capture_output=True,
        text=True,
        timeout=60,
    )
    if token == "Sites.FullControl.All":
        assert result.returncode == 0, result.stderr
    else:
        assert result.returncode != 0 and "accessDenied" in result.stderr, result


@SEED_BASHES
def test_vault_seed_site_steps_use_the_sites_token_off_the_command_line(
    tmp_path: Path, bash: str
) -> None:
    """Site permission calls use the Sites.FullControl.All token.

    The token reaches ``az`` through a private file the CLI expands
    (``Authorization=@path``), never as an argument any local process can read,
    and the file is gone once the run ends. The directory and site-lookup calls
    keep the CLI's own token.
    """
    token = _sites_token()
    result, calls, _ = _run_seed(tmp_path, _seed_tenant(), bash, token)
    assert result.returncode == 0, result.stderr
    site_calls = _site_calls(calls)
    assert {c[c.index("--method") + 1] for c in site_calls} == {"GET", "POST"}
    headers = {_auth_header(c) for c in site_calls}
    assert len(headers) == 1 and next(iter(headers), "").startswith("Authorization=@"), headers
    token_file = Path(next(iter(headers)).split("@", 1)[1])
    assert not token_file.exists(), "the token file outlives the run"
    assert all(_auth_header(c) is None for c in calls if c not in site_calls)
    assert all(token not in " ".join(c) for c in calls), "the token reached a command line"


@SEED_BASHES
def test_vault_seed_stops_without_the_full_control_scope(tmp_path: Path, bash: str) -> None:
    """A token lacking Sites.FullControl.All stops the run before step 3.

    The site write scope is not enough: Graph refuses the site-permission calls
    without full control, so the run names the missing scope instead of failing
    on a 403 halfway through.
    """
    token = _sites_token("Sites.ReadWrite.All Files.ReadWrite.All")
    result, calls, final = _run_seed(tmp_path, _seed_tenant(), bash, token)
    assert result.returncode != 0, "a token without full control must stop the run"
    assert "Sites.FullControl.All" in result.stderr, result.stderr
    assert _site_calls(calls) == []
    assert final["sites"][0]["permissions"] == [] and final["uploads"] == []


@SEED_BASHES
def test_vault_seed_stops_when_the_tenant_lookup_fails(tmp_path: Path, bash: str) -> None:
    """The run resolves the signed-in tenant, which a minted token is bound to;
    a failed lookup stops it before any site call.
    """
    state = _seed_tenant()
    state["faults"] = [
        {"contains": ["account", "show"], "message": "Please run 'az login'.", "code": 1}
    ]
    result, calls, final = _run_seed(tmp_path, state, bash)
    assert result.returncode != 0, "a failed tenant lookup must stop the run"
    assert calls[-1][:2] == ["account", "show"], "nothing may run after the failed lookup"
    assert _site_calls(calls) == []
    assert final["uploads"] == []


# --- Executed Key Vault secret load -------------------------------------------
#
# The loader runs, under every available bash, against stand-ins for ``az`` and
# ``openssl`` that record each call's argument vector. Secret values must reach
# the CLI through files, never on a command line, where any local process can
# read them.


_FAKE_KV_TOOLS: Final[str] = r"""
import json, os, sys
from pathlib import Path

state_path = Path(os.environ["KV_STATE"])
state = json.loads(state_path.read_text())
tool = Path(sys.argv[0]).name
args = sys.argv[1:]
with open(os.environ["KV_CALLS"], "a") as stream:
    stream.write(json.dumps([tool, *args]) + "\n")
joined = " ".join([tool, *args])
for fault in state.get("faults", []):
    if all(token in joined for token in fault):
        sys.exit("ERROR: injected failure")

def arg(flag):
    return args[args.index(flag) + 1]

if tool == "openssl":
    if args[:2] == ["rand", "-hex"]:
        print("ab" * int(args[2]))
    elif args[0] == "pkcs12":
        source = arg("-passin")
        assert source.startswith("file:"), source
        if Path(source[5:]).read_text() != state["pfx_password"]:
            sys.exit("Mac verify error: invalid password?")
        print("-----BEGIN CERTIFICATE-----\nleaf\n-----END CERTIFICATE-----")
        print("-----BEGIN CERTIFICATE-----\nintermediate\n-----END CERTIFICATE-----")
    else:
        sys.exit(f"fake openssl: unsupported {args}")
elif args[:3] == ["keyvault", "secret", "set"]:
    assert "--value" not in args, "a secret value was passed on the command line"
    assert arg("--encoding") == "utf-8"
    state["secrets"][arg("--name")] = Path(arg("--file")).read_text()
elif args[:3] == ["keyvault", "secret", "list"]:
    assert arg("--query") == "[?name=='sage-ingress-key'].id"
    if "sage-ingress-key" in state["secrets"]:
        print("https://kv.example/secrets/sage-ingress-key")
elif args[:3] == ["keyvault", "certificate", "import"]:
    password = arg("--password")
    assert password.startswith("@"), "the bundle password was passed on the command line"
    if Path(password[1:]).read_text() != state["pfx_password"]:
        sys.exit("ERROR: the bundle password is wrong")
    state["certificates"][arg("--name")] = arg("--file")
elif args[:4] == ["keyvault", "certificate", "contact", "list"]:
    # The service answers a vault that has never held a contact with an error,
    # not an empty list.
    if not state["contacts"]:
        sys.exit("ERROR: (ContactsNotFound) Contacts not found")
    rendered = {
        "contactList": [{"emailAddress": email} for email in state["contacts"]],
        "id": "https://kv.example/certificates/contacts",
    }
    if "--query" not in args:
        print(json.dumps(rendered))
    else:
        assert arg("-o") == "tsv", args
        # Evaluate dotted fields and list projections against the rendered
        # object. Missing fields and projections on non-lists yield no values.
        def project(value, path):
            if not path:
                return [value] if value is not None else []
            field, _, rest = path.partition(".")
            flatten = field.endswith("[]")
            key = field[:-2] if flatten else field
            selected = value.get(key) if key and isinstance(value, dict) else (
                value if not key else None
            )
            if flatten:
                if not isinstance(selected, list):
                    return []
                return [item for entry in selected for item in project(entry, rest)]
            return project(selected, rest)
        print("\n".join(str(value) for value in project(rendered, arg("--query"))))
elif args[:4] == ["keyvault", "certificate", "contact", "add"]:
    # The CLI reads the vault's contacts, refuses an exact duplicate and writes
    # the list back; it handles a vault with none itself.
    email = arg("--email")
    if email in state["contacts"]:
        sys.exit(f"ERROR: contact '{email}' already exists")
    state["contacts"].append(email)
elif args[:3] == ["keyvault", "certificate", "set-attributes"]:
    # The CLI converts the policy's keys to snake case and keeps only the
    # fields it knows; an unknown spelling is dropped, and the update is then a
    # silent no-op.
    import re
    def snake(item):
        if isinstance(item, dict):
            return {re.sub(r"(?<!^)(?=[A-Z])", "_", k).lower(): snake(v) for k, v in item.items()}
        if isinstance(item, list):
            return [snake(x) for x in item]
        return item
    source = arg("--policy")
    assert source.startswith("@"), source
    policy = snake(json.loads(Path(source[1:]).read_text()))
    actions = policy.get("lifetime_actions")
    if actions and not state.get("policy_noop"):
        state["policies"][arg("--name")] = [
            {"action": a["action"]["action_type"], "days": a["trigger"].get("days_before_expiry")}
            for a in actions
        ]
elif args[:3] == ["keyvault", "certificate", "show"]:
    assert arg("--query") == (
        "policy.lifetimeActions[?action.actionType=='EmailContacts'].trigger.daysBeforeExpiry"
    ), args
    for action in state["policies"].get(arg("--name"), []):
        if action["action"] == "EmailContacts":
            print(action["days"])
else:
    sys.exit(f"fake az: unsupported {args}")
state_path.write_text(json.dumps(state))
"""

_KV_INPUTS: Final[dict[str, str]] = {
    "ANTHROPIC_API_KEY": "sk-anthropic-sentinel-0001",  # gitleaks:allow test sentinel
    "BFF_CLIENT_SECRET": "bff-secret-sentinel-0002",  # gitleaks:allow test sentinel
    "WILDCARD_TLS_PFX_PASSWORD": "pfx-password-sentinel-0003",  # gitleaks:allow test sentinel
}


#: The certificate's expiry contacts, as the loader and the notice script take them.
_KV_CONTACTS: Final[str] = "cert-owner@example.org,ops@example.org"


def _run_kv_load(
    tmp_path: Path,
    state: dict,
    bash: str = "bash",
    script: Path = KEY_VAULT,
    args: tuple[str, ...] = (),
    **env: str | None,
) -> tuple:
    """Run ``script`` with ``args`` against the stand-ins. ``env`` overrides
    the defaults; a value of ``None`` removes that variable."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    for tool in ("az", "openssl"):
        path = bin_dir / tool
        path.write_text(f"#!{sys.executable} -IS\n" + _FAKE_KV_TOOLS)
        path.chmod(0o755)
    state_path = tmp_path / "kv-state.json"
    state_path.write_text(json.dumps(state))
    calls_path = tmp_path / "kv-calls.jsonl"
    calls_path.write_text("")
    scratch = tmp_path / "tmp"
    scratch.mkdir(exist_ok=True)
    pfx = tmp_path / "wildcard.pfx"
    pfx.write_bytes(b"pfx-bytes")
    run_env: dict[str, str] = {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "HOME": str(tmp_path),
        "TMPDIR": str(scratch),
        "KV_STATE": str(state_path),
        "KV_CALLS": str(calls_path),
        "KEY_VAULT_NAME": "kv-test",
        "WILDCARD_TLS_PFX_PATH": str(pfx),
        "CERT_EXPIRY_CONTACTS": _KV_CONTACTS,
        **_KV_INPUTS,
    }
    for name, value in env.items():
        if value is None:
            run_env.pop(name, None)
        else:
            run_env[name] = value
    result = subprocess.run(
        [bash, str(script), *args],
        cwd=REPO_ROOT,
        env=run_env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    calls = [json.loads(line) for line in calls_path.read_text().splitlines()]
    return result, calls, json.loads(state_path.read_text()), scratch


def _kv_state(**extra: object) -> dict:
    return {
        "secrets": {},
        "certificates": {},
        "contacts": [],
        "policies": {},
        "pfx_password": _KV_INPUTS["WILDCARD_TLS_PFX_PASSWORD"],
        "faults": [],
        **extra,
    }


@SEED_BASHES
def test_key_vault_load_keeps_secrets_off_the_command_line(tmp_path: Path, bash: str) -> None:
    """Every secret and the bundle password reach the CLI through files; no
    value appears in any recorded argument vector, and the vault holds exactly
    the supplied values. The scratch files are removed when the run ends.
    """
    result, calls, final, scratch = _run_kv_load(tmp_path, _kv_state(), bash)
    assert result.returncode == 0, result.stderr
    argv = "\n".join(" ".join(call) for call in calls)
    for name, value in _KV_INPUTS.items():
        assert value not in argv, f"{name} appeared on a command line"
    assert final["secrets"]["anthropic-api-key"] == _KV_INPUTS["ANTHROPIC_API_KEY"]
    assert final["secrets"]["bff-client-secret"] == _KV_INPUTS["BFF_CLIENT_SECRET"]
    assert "wildcard-tls" in final["certificates"]
    generated = final["secrets"]["sage-ingress-key"]
    assert re.fullmatch(r"[0-9a-f]{64}", generated), generated
    assert generated not in argv, "the generated ingress key appeared on a command line"
    assert list(scratch.iterdir()) == [], "scratch files outlived the run"


@SEED_BASHES
def test_key_vault_load_keeps_an_existing_ingress_key(tmp_path: Path, bash: str) -> None:
    """A re-run leaves the ingress key in place, so the gateway and SAGE keep
    agreeing on it; rotating it is a deliberate step, not a side effect.
    """
    state = _kv_state(secrets={"sage-ingress-key": "existing"})
    result, calls, final, _ = _run_kv_load(tmp_path, state, bash)
    assert result.returncode == 0, result.stderr
    assert final["secrets"]["sage-ingress-key"] == "existing"
    assert not [c for c in calls if "sage-ingress-key" in c and "set" in c]


@SEED_BASHES
def test_key_vault_load_stops_when_the_ingress_key_lookup_fails(tmp_path: Path, bash: str) -> None:
    """A failed lookup stops the run; it never reads as "absent" and replaces
    a key the gateway and SAGE already share.
    """
    state = _kv_state(secrets={"sage-ingress-key": "existing"}, faults=[["secret", "list"]])
    result, _, final, scratch = _run_kv_load(tmp_path, state, bash)
    assert result.returncode != 0, "a failed lookup must stop the run"
    assert final["secrets"]["sage-ingress-key"] == "existing"
    assert list(scratch.iterdir()) == [], "scratch files outlived the failed run"


# --- Executed certificate expiry notice ---------------------------------------
#
# The notice script makes the deployment's own Key Vault email the certificate's
# owner before expiry, so the notice names a holder the owner may not know of.
# Contacts are vault-wide: the script adds, and never removes, so another
# workload's contacts survive it.

_WRITES: Final[tuple[tuple[str, ...], ...]] = (
    ("keyvault", "secret", "set"),
    ("keyvault", "certificate", "import"),
    ("keyvault", "certificate", "contact", "add"),
    ("keyvault", "certificate", "contact", "delete"),
    ("keyvault", "certificate", "set-attributes"),
)


def _writes(calls: list[list[str]]) -> list[list[str]]:
    return [
        c for c in calls if c[0] == "az" and any(tuple(c[1 : 1 + len(w)]) == w for w in _WRITES)
    ]


def _call_index(calls: list[list[str]], *prefix: str) -> list[int]:
    return [i for i, c in enumerate(calls) if tuple(c[1 : 1 + len(prefix)]) == prefix]


def _run_notice(tmp_path: Path, state: dict, bash: str, **env: str | None) -> tuple:
    return _run_kv_load(tmp_path, state, bash, script=EXPIRY_NOTICE, **env)


def _run_fake_contact_list(
    tmp_path: Path, contacts: list[str], query: str | None
) -> subprocess.CompletedProcess[str]:
    az = tmp_path / "az"
    az.write_text(f"#!{sys.executable} -IS\n" + _FAKE_KV_TOOLS)
    az.chmod(0o755)
    state_path = tmp_path / "state.json"
    state_path.write_text(json.dumps(_kv_state(contacts=contacts)))
    args = [str(az), "keyvault", "certificate", "contact", "list", "--vault-name", "kv-test"]
    if query is not None:
        args += ["--query", query, "-o", "tsv"]
    return subprocess.run(
        args,
        env={"KV_STATE": str(state_path), "KV_CALLS": str(tmp_path / "calls.jsonl")},
        capture_output=True,
        text=True,
        timeout=30,
    )


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("contactList[].emailAddress", ["Cert-Owner@Example.org", "ops@example.org"]),
        ("[].email", []),
        ("contactList[].email", []),
        ("contacts[].emailAddress", []),
    ],
    ids=["rendered-path", "wrong-root-shape", "missing-member", "missing-list"],
)
def test_certificate_contact_fake_applies_query_to_rendered_shape(
    tmp_path: Path, query: str, expected: list[str]
) -> None:
    result = _run_fake_contact_list(tmp_path, ["Cert-Owner@Example.org", "ops@example.org"], query)
    assert result.returncode == 0, result.stderr
    assert result.stdout.split() == expected


def test_certificate_contact_fake_renders_cli_object(tmp_path: Path) -> None:
    result = _run_fake_contact_list(tmp_path, ["Cert-Owner@Example.org"], None)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {
        "contactList": [{"emailAddress": "Cert-Owner@Example.org"}],
        "id": "https://kv.example/certificates/contacts",
    }


def test_certificate_contact_fake_refuses_contactless_vault(tmp_path: Path) -> None:
    result = _run_fake_contact_list(tmp_path, [], "contactList[].emailAddress")
    assert result.returncode != 0
    assert "ContactsNotFound" in result.stderr
    assert result.stdout == ""


@SEED_BASHES
def test_expiry_notice_adds_contacts_and_sets_the_lifetime_action(
    tmp_path: Path, bash: str
) -> None:
    """The listed contacts join the vault's, which keep any it already had, and
    the certificate emails them 30 days before expiry by default."""
    state = _kv_state(contacts=["other-workload@example.net"])
    result, calls, final, scratch = _run_notice(tmp_path, state, bash)
    assert result.returncode == 0, result.stderr
    assert final["contacts"] == [
        "other-workload@example.net",
        "cert-owner@example.org",
        "ops@example.org",
    ]
    assert final["policies"]["wildcard-tls"] == [{"action": "EmailContacts", "days": 30}]
    assert not _call_index(calls, "keyvault", "certificate", "contact", "delete")
    assert list(scratch.iterdir()) == [], "scratch files outlived the run"


@SEED_BASHES
def test_expiry_notice_rerun_adds_nothing(tmp_path: Path, bash: str) -> None:
    first, _, state, _ = _run_notice(tmp_path / "first", _kv_state(), bash)
    assert first.returncode == 0, first.stderr
    again, calls, final, _ = _run_notice(tmp_path / "again", state, bash)
    assert again.returncode == 0, again.stderr
    assert not _call_index(calls, "keyvault", "certificate", "contact", "add"), calls
    assert final["contacts"] == state["contacts"]
    assert final["policies"] == state["policies"]


@SEED_BASHES
@pytest.mark.parametrize(
    ("listed", "given"),
    [
        (["Cert-Owner@Example.org", "OPS@example.org"], _KV_CONTACTS),
        (["cert-owner@example.org", "ops@example.org"], "Cert-Owner@Example.org,OPS@example.org"),
    ],
    ids=["mixed-case-listing", "mixed-case-input"],
)
def test_expiry_notice_matches_existing_contacts_ignoring_case(
    tmp_path: Path, bash: str, listed: list[str], given: str
) -> None:
    """Case is ignored on both sides: the service's own duplicate check is
    exact, so a missed match would add a second, differently-cased contact."""
    state = _kv_state(contacts=list(listed))
    result, calls, final, _ = _run_notice(tmp_path, state, bash, CERT_EXPIRY_CONTACTS=given)
    assert result.returncode == 0, result.stderr
    assert not _call_index(calls, "keyvault", "certificate", "contact", "add"), calls
    assert final["contacts"] == listed


@SEED_BASHES
def test_expiry_notice_finds_a_contact_at_the_head_of_a_long_listing(
    tmp_path: Path, bash: str
) -> None:
    """A match on the first line of a listing larger than a pipe buffer still
    counts. A writer cut off by the early match must not turn it into a miss,
    which would add a second, differently-cased contact."""
    listed = ["Cert-Owner@Example.org"]
    listed += [f"other-workload-{n:05d}@example.net" for n in range(8000)]
    state = _kv_state(contacts=list(listed))
    result, calls, final, _ = _run_notice(
        tmp_path, state, bash, CERT_EXPIRY_CONTACTS="cert-owner@example.org"
    )
    assert result.returncode == 0, result.stderr
    assert not _call_index(calls, "keyvault", "certificate", "contact", "add"), calls
    assert final["contacts"] == listed


@SEED_BASHES
@pytest.mark.parametrize(
    "listed",
    ["not-cert-owner@example.org", "cert-owner@example.org.example", "cert-owner@example-org"],
    ids=["longer-at-the-head", "longer-at-the-tail", "dot-is-literal"],
)
def test_expiry_notice_adds_a_contact_that_only_resembles_a_listed_one(
    tmp_path: Path, bash: str, listed: str
) -> None:
    """Only the whole address, taken literally, counts as already present."""
    state = _kv_state(contacts=[listed])
    result, _, final, _ = _run_notice(
        tmp_path, state, bash, CERT_EXPIRY_CONTACTS="cert-owner@example.org"
    )
    assert result.returncode == 0, result.stderr
    assert final["contacts"] == [listed, "cert-owner@example.org"]


@SEED_BASHES
def test_expiry_notice_takes_a_contactless_vault(tmp_path: Path, bash: str) -> None:
    """A vault that has never held a contact answers the listing with an error;
    that is an empty list, not a failure."""
    result, _, final, _ = _run_notice(tmp_path, _kv_state(), bash)
    assert result.returncode == 0, result.stderr
    assert final["contacts"] == ["cert-owner@example.org", "ops@example.org"]


@SEED_BASHES
def test_expiry_notice_counts_an_already_present_contact_as_added(
    tmp_path: Path, bash: str
) -> None:
    """When the listing is unavailable, adding a contact the vault already
    holds is refused as a duplicate, which is the state the run wants."""
    state = _kv_state(contacts=["cert-owner@example.org"], faults=[["contact", "list"]])
    result, _, final, _ = _run_notice(tmp_path, state, bash)
    assert result.returncode == 0, result.stderr
    assert final["contacts"] == ["cert-owner@example.org", "ops@example.org"]


@SEED_BASHES
def test_expiry_notice_stops_when_a_contact_cannot_be_added(tmp_path: Path, bash: str) -> None:
    state = _kv_state(faults=[["contact", "add"]])
    result, calls, final, _ = _run_notice(tmp_path, state, bash)
    assert result.returncode != 0
    assert final["policies"] == {}
    assert not _call_index(calls, "keyvault", "certificate", "set-attributes")


@SEED_BASHES
def test_expiry_notice_window_is_configurable(tmp_path: Path, bash: str) -> None:
    result, _, final, _ = _run_notice(tmp_path, _kv_state(), bash, CERT_EXPIRY_NOTICE_DAYS="45")
    assert result.returncode == 0, result.stderr
    assert final["policies"]["wildcard-tls"] == [{"action": "EmailContacts", "days": 45}]


@SEED_BASHES
def test_expiry_notice_fails_when_the_policy_does_not_read_back(tmp_path: Path, bash: str) -> None:
    """An update the service accepted but did not apply reads back without the
    action, and the run must say so rather than report success."""
    result, _, _, _ = _run_notice(tmp_path, _kv_state(policy_noop=True), bash)
    assert result.returncode != 0
    assert "EmailContacts" in result.stderr, result.stderr


@SEED_BASHES
def test_expiry_notice_fails_when_the_read_back_window_only_contains_the_requested_one(
    tmp_path: Path, bash: str
) -> None:
    """An earlier 300-day action left in place must not pass for the 30 requested."""
    earlier = {"wildcard-tls": [{"action": "EmailContacts", "days": 300}]}
    result, _, _, _ = _run_notice(tmp_path, _kv_state(policies=earlier, policy_noop=True), bash)
    assert result.returncode != 0
    assert "read: '300'" in result.stderr, result.stderr


@SEED_BASHES
@pytest.mark.parametrize(
    "env",
    [
        {"CERT_EXPIRY_CONTACTS": None},
        {"CERT_EXPIRY_CONTACTS": ""},
        {"CERT_EXPIRY_CONTACTS": " , "},
        {"CERT_EXPIRY_CONTACTS": "not-an-address"},
        {"CERT_EXPIRY_CONTACTS": "owner@example.org,-x@example.org"},
        {"CERT_EXPIRY_CONTACTS": "owner@example.org\nops@example.org"},
        {"CERT_EXPIRY_CONTACTS": "owner@@example.org"},
        {"CERT_EXPIRY_NOTICE_DAYS": "0"},
        {"CERT_EXPIRY_NOTICE_DAYS": "thirty"},
        {"CERT_EXPIRY_NOTICE_DAYS": "-3"},
    ],
    ids=[
        "contacts-unset",
        "contacts-empty",
        "contacts-blank",
        "no-at-sign",
        "option-shaped",
        "control-character",
        "two-at-signs",
        "days-zero",
        "days-word",
        "days-negative",
    ],
)
def test_expiry_notice_refuses_malformed_input_before_any_call(
    tmp_path: Path, bash: str, env: dict[str, str | None]
) -> None:
    result, calls, _, _ = _run_notice(tmp_path, _kv_state(), bash, **env)
    assert result.returncode != 0
    assert not [c for c in calls if c[0] == "az"], calls


@SEED_BASHES
def test_expiry_notice_validate_only_makes_no_call(tmp_path: Path, bash: str) -> None:
    """Valid input passes the check without reaching Azure, so a caller can
    validate before writing anything of its own."""
    result, calls, final, _ = _run_kv_load(
        tmp_path, _kv_state(), bash, script=EXPIRY_NOTICE, args=("--validate-only",)
    )
    assert result.returncode == 0, result.stderr
    assert calls == [], calls
    assert final["contacts"] == [] and final["policies"] == {}


@SEED_BASHES
def test_key_vault_load_sets_the_expiry_notice_after_the_import(tmp_path: Path, bash: str) -> None:
    """Every import, the first and each renewal, re-asserts the notice, so it
    holds whether or not a new version keeps the previous policy."""
    result, calls, final, _ = _run_kv_load(tmp_path, _kv_state(), bash)
    assert result.returncode == 0, result.stderr
    (imported,) = _call_index(calls, "keyvault", "certificate", "import")
    policy = _call_index(calls, "keyvault", "certificate", "set-attributes")
    assert policy and min(policy) > imported, calls
    assert final["contacts"] == ["cert-owner@example.org", "ops@example.org"]
    assert final["policies"]["wildcard-tls"] == [{"action": "EmailContacts", "days": 30}]


@SEED_BASHES
@pytest.mark.parametrize("contacts", [None, "not-an-address"], ids=["unset", "malformed"])
def test_key_vault_load_refuses_bad_contacts_before_any_write(
    tmp_path: Path, bash: str, contacts: str | None
) -> None:
    result, calls, _, _ = _run_kv_load(tmp_path, _kv_state(), bash, CERT_EXPIRY_CONTACTS=contacts)
    assert result.returncode != 0
    assert not _writes(calls), calls


@pytest.mark.parametrize("suffix", ["", "staging", "A-2"])
@pytest.mark.parametrize("group_override", [None, "", _GROUP, "separate-access"])
def test_entra_environment_names_and_independent_group(
    tmp_path: Path, suffix: str, group_override: str | None
) -> None:
    group_name = group_override or _GROUP
    env = {"ENTRA_APP_SUFFIX": suffix}
    if group_override is not None:
        env["PROVISIONING_GROUP_NAME"] = group_override
    result, calls, state = _run_entra(tmp_path, _seed_directory(), env, bare_ids=True)
    assert result.returncode == 0, result.stderr
    names = [f"{base}-{suffix}" if suffix else base for base in (_SAGE_APP, _BFF_APP, _MCP_APP)]
    assert {a["displayName"] for a in state["apps"]} == set(names)
    assert {g["displayName"] for g in state["groups"]} == {group_name}
    group = _group(state, group_name)
    for name in names:
        assert any(
            c[:3] == ["ad", "app", "list"]
            and c[c.index("--filter") + 1] == f"displayName eq '{name}'"
            for c in calls
        )
        sp = _sp_of(state, name)
        assert sp["appRoleAssignmentRequired"] is True
        assert any(
            a["principalId"] == group["id"] and a["resourceId"] == sp["id"]
            for a in state["assignments"]
        )
    again, _, rerun = _run_entra(tmp_path, state, env, bare_ids=True)
    assert again.returncode == 0, again.stderr
    for key in ("apps", "sps", "groups", "assignments"):
        assert rerun[key] == state[key]


@pytest.mark.parametrize(
    "suffix",
    ["bad name", "' or displayName eq 'other", "line\nbreak", "-stage", "a_b", "é", "a.b", "a\t"],
)
def test_entra_invalid_suffix_makes_no_directory_calls(tmp_path: Path, suffix: str) -> None:
    before = _seed_directory()
    result, calls, state = _run_entra(tmp_path, before, {"ENTRA_APP_SUFFIX": suffix})
    assert result.returncode != 0
    assert "ENTRA_APP_SUFFIX" in result.stderr
    assert calls == []
    assert state == before


def test_entra_environment_isolation_and_rerun(
    tmp_path: Path, first_entra_run: Callable[..., tuple]
) -> None:
    first, _, original = first_entra_run(bare_ids=True)
    assert first.returncode == 0, first.stderr
    _app(original, _BFF_APP)["web"]["redirectUris"].append("https://extra.example.test/callback")
    _app(original, _MCP_APP)["publicClient"]["redirectUris"].append("http://localhost:9876/extra")
    snapshot = json.loads(json.dumps(original))
    env = {
        "ENTRA_APP_SUFFIX": "stage",
        "BFF_HOSTNAME": "stage-bff.example.test",
        "SAGE_PUBLIC_HOSTNAME": "stage-sage.example.test",
        "MCP_CLIENT_REDIRECT_URI": "http://127.0.0.1:9877/callback",
    }
    second, calls, combined = _run_entra(tmp_path, original, env, bare_ids=True)
    assert second.returncode == 0, second.stderr
    assert len(combined["apps"]) == 6
    assert combined["groups"] == snapshot["groups"]
    shared_group = _group(combined)
    for base in (_SAGE_APP, _BFF_APP, _MCP_APP):
        for name in (base, f"{base}-stage"):
            sp = _sp_of(combined, name)
            assert any(
                a["principalId"] == shared_group["id"] and a["resourceId"] == sp["id"]
                for a in combined["assignments"]
            )
    for key in ("apps", "sps", "groups", "assignments"):
        for old in snapshot[key]:
            assert next(item for item in combined[key] if item["id"] == old["id"]) == old
    for old in snapshot["grants"]:
        assert old in combined["grants"]
    resource = _app(combined, f"{_SAGE_APP}-stage")
    for base in (_BFF_APP, _MCP_APP):
        client = _app(combined, f"{base}-stage")
        assert any(
            p["resourceAppId"] == resource["appId"] for p in client["requiredResourceAccess"]
        )
        assert any(
            g["clientId"] == _sp_of(combined, f"{base}-stage")["id"]
            and g["resourceId"] == _sp_of(combined, f"{_SAGE_APP}-stage")["id"]
            and g["scope"] == "Sage.Access"
            for g in combined["grants"]
        )
    _app(combined, f"{_BFF_APP}-stage")["web"]["redirectUris"].append(
        "https://stage-extra.example.test/callback"
    )
    _app(combined, f"{_MCP_APP}-stage")["publicClient"]["redirectUris"].append(
        "http://localhost:9878/extra"
    )
    for rerun_env in ({}, env):
        result, _, rerun = _run_entra(tmp_path, combined, rerun_env, bare_ids=True)
        assert result.returncode == 0, result.stderr
        for key in ("apps", "sps", "groups", "assignments"):
            assert rerun[key] == combined[key]
        combined = rerun
    for name, platform, extra in (
        (_BFF_APP, "web", "https://extra.example.test/callback"),
        (_MCP_APP, "publicClient", "http://localhost:9876/extra"),
        (f"{_BFF_APP}-stage", "web", "https://stage-extra.example.test/callback"),
        (f"{_MCP_APP}-stage", "publicClient", "http://localhost:9878/extra"),
    ):
        assert extra in _app(combined, name)[platform]["redirectUris"]


@pytest.mark.parametrize("fault", ["duplicate", "lookup-failure", "lookalike"])
def test_entra_suffixed_lookup_guards(
    tmp_path: Path, first_entra_run: Callable[..., tuple], fault: str
) -> None:
    env = {"ENTRA_APP_SUFFIX": "stage"}
    first, _, state = first_entra_run(env, bare_ids=True)
    assert first.returncode == 0, first.stderr
    name = f"{_BFF_APP}-stage"
    if fault in ("duplicate", "lookalike"):
        extra = json.loads(json.dumps(_app(state, name)))
        extra.update(id=str(uuid.uuid4()), appId=str(uuid.uuid4()))
        if fault == "lookalike":
            extra["displayName"] += "-old"
        state["apps"].append(extra)
    else:
        state["faults"] = [
            {
                "contains": ["ad", "app", "list", f"displayName eq '{name}'"],
                "message": "Service unavailable.",
                "code": 1,
            }
        ]
    result, calls, final = _run_entra(tmp_path, state, env, bare_ids=True)
    assert (result.returncode == 0) == (fault == "lookalike"), result.stderr
    assert final["apps"] == state["apps"]
    assert not [c for c in calls if c[:3] == ["ad", "app", "create"]]
    if fault == "duplicate":
        assert name in result.stderr and "exactly one" in result.stderr
    if fault == "lookalike":
        assert len(final["apps"]) == 4
        assert next(a for a in final["apps"] if a["id"] == extra["id"]) == extra


@pytest.mark.parametrize("suffix", ["", "stage"])
def test_entra_runbook_names_and_deploy_reader_grant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, suffix: str
) -> None:
    runbook = _text(PROCESS_DIR / "entra-app-registrations.md")
    blocks = re.findall(r"```bash\n(.*?)```", runbook, re.S)
    naming = next(b for b in blocks if 'ENTRA_APP_SUFFIX="${ENTRA_APP_SUFFIX:-}"' in b)
    creates = []
    for variable in ("SAGE_APP_ID", "BFF_APP_ID", "MCP_CLIENT_APP_ID"):
        block = next(b for b in blocks if f'{variable}="$(az ad app list' in b)
        block = (
            block.replace("<BFF_HOSTNAME>", "bff.example.test")
            .replace("<AUTH_CALLBACK_PATH>", "app/auth/callback")
            .replace("<MCP_CLIENT_REDIRECT_URI entry>", "http://127.0.0.1/callback")
        )
        creates.append(block.split("\nfi", 1)[0] + "\nfi\n")
    manual = tmp_path / "manual.sh"
    manual.write_text("set -euo pipefail\n" + naming + "\n".join(creates))
    env = {"ENTRA_APP_SUFFIX": suffix}
    with monkeypatch.context() as patch:
        patch.setattr(sys.modules[__name__], "ENTRA", manual)
        created, _, state = _run_entra(tmp_path, _seed_directory(), env, bare_ids=True)
    assert created.returncode == 0, created.stderr
    names = [f"{base}-{suffix}" if suffix else base for base in (_SAGE_APP, _BFF_APP, _MCP_APP)]
    assert {a["displayName"] for a in state["apps"]} == set(names)
    built, _, state = _run_entra(tmp_path, state, env, bare_ids=True)
    assert built.returncode == 0, built.stderr
    deploy_doc = _text(PROCESS_DIR / "azure-deployment.md")
    grant = next(
        b
        for b in re.findall(r"```bash\n(.*?)```", deploy_doc, re.S)
        if b.startswith('SAGE_APP_ID="$(az ad app list')
    )
    manual.write_text("set -euo pipefail\n" + naming + grant)
    with monkeypatch.context() as patch:
        patch.setattr(sys.modules[__name__], "ENTRA", manual)
        granted, calls, final = _run_entra(
            tmp_path, state, {**env, "APP_ID": _app(state, names[1])["appId"]}, bare_ids=True
        )
    assert granted.returncode == 0, granted.stderr
    sage_sp = _sp_of(final, names[0])
    deploy_sp = _sp_of(final, names[1])
    role = _app(final, names[0])["appRoles"][0]["id"]
    assert any(
        a["principalId"] == deploy_sp["id"]
        and a["resourceId"] == sage_sp["id"]
        and a["appRoleId"] == role
        for a in final["assignments"]
    )
    assert _assignment_posts(calls, deploy_sp["id"])


# These exercise the shipped entry point against persisted directory
# state, including the fresh-scope validation that the old double omitted.
def test_entra_fresh_scope_staged_before_preauthorization(
    first_entra_run: Callable[..., tuple],
) -> None:
    result, calls, state = first_entra_run()
    assert result.returncode == 0, result.stderr
    app = _app(state, _SAGE_APP)
    patches = _rest_calls(calls, "PATCH", f"/applications/{app['id']}")
    bodies = [json.loads(calls[i][calls[i].index("--body") + 1]) for i in patches]
    scope_write = next(
        i for i, b in enumerate(bodies) if "oauth2PermissionScopes" in b.get("api", {})
    )
    pre_write = next(
        i for i, b in enumerate(bodies) if "preAuthorizedApplications" in b.get("api", {})
    )
    assert scope_write < pre_write
    assert app["api"]["requestedAccessTokenVersion"] == 2
    assert app["api"]["preAuthorizedApplications"][0]["delegatedPermissionIds"] == [
        app["api"]["oauth2PermissionScopes"][0]["id"]
    ]


def test_entra_exact_consent_and_third_run_stability(
    tmp_path: Path, first_entra_run: Callable[..., tuple]
) -> None:
    result, _, state = first_entra_run()
    assert result.returncode == 0, result.stderr
    sage = _sp_of(state, _SAGE_APP)
    graph = next(s for s in state["sps"] if s["displayName"] == "Microsoft Graph")
    expected = {
        (_sp_of(state, _BFF_APP)["id"], sage["id"], "Sage.Access"),
        (_sp_of(state, _MCP_APP)["id"], sage["id"], "Sage.Access"),
        (_sp_of(state, _MCP_APP)["id"], graph["id"], "offline_access"),
    }
    assert {(g["clientId"], g["resourceId"], g["scope"]) for g in state["grants"]} == expected
    assert all(
        g["consentType"] == "AllPrincipals" and g["principalId"] is None for g in state["grants"]
    )
    baseline = json.loads(json.dumps(state))
    for _ in range(2):
        result, calls, state = _run_entra(tmp_path, state)
        assert result.returncode == 0, result.stderr
        for key in ("apps", "sps", "groups", "assignments", "grants"):
            assert state[key] == baseline[key]
        assert not any(c[:4] == ["ad", "app", "permission", "admin-consent"] for c in calls)
        assert not _rest_calls(calls, "POST", "/oauth2PermissionGrants")


def test_entra_backoff_clock_does_not_accelerate_process_wait(tmp_path: Path) -> None:
    state = _seed_directory()
    state["delay_rest_exit"] = 5
    result, _, state = _run_entra(tmp_path, state)
    assert result.returncode == 0, result.stderr
    assert state["delayed_rest_exits"] == 5
    assert len(state["grants"]) == 3


def test_entra_delayed_resource_and_uncertain_grant(tmp_path: Path) -> None:
    state = _seed_directory()
    state["sp_visibility_delay"] = 2
    state["uncertain_grant_write"] = True
    result, calls, state = _run_entra(tmp_path, state)
    assert result.returncode == 0, result.stderr
    assert state["sp_visibility_delay"] == 0
    sage_sp = _sp_of(state, _SAGE_APP)
    assert len(_rest_calls(calls, "GET", f"/servicePrincipals/{sage_sp['id']}")) >= 3
    grant_reads = [
        c
        for c in calls
        if c[:1] == ["rest"] and "GET" in c and any("/oauth2PermissionGrants?" in arg for arg in c)
    ]
    assert len(grant_reads) >= 10, (
        "uncertain committed write must survive a temporarily stale grant list"
    )
    assert len(state["grants"]) == 3
    assert len(_rest_calls(calls, "POST", "/oauth2PermissionGrants")) == 3


def test_entra_repairs_duplicates_preserving_unrelated_state(
    tmp_path: Path, first_entra_run: Callable[..., tuple]
) -> None:
    result, _, state = first_entra_run()
    assert result.returncode == 0, result.stderr
    sage, bff = _app(state, _SAGE_APP), _app(state, _BFF_APP)
    extra_scope = {"id": str(uuid.uuid4()), "value": "Extra", "isEnabled": True, "type": "Admin"}
    extra_role = {
        "id": str(uuid.uuid4()),
        "value": "Extra.Role",
        "isEnabled": True,
        "allowedMemberTypes": ["User"],
    }
    extra_pre = {"appId": str(uuid.uuid4()), "delegatedPermissionIds": [extra_scope["id"]]}
    sage["api"]["oauth2PermissionScopes"].append(extra_scope)
    sage["api"]["preAuthorizedApplications"].append(extra_pre)
    sage["api"]["acceptMappedClaims"] = True
    sage["appRoles"].append(extra_role)
    # Force both replacement-write phases while retaining unrelated entries.
    sage["api"]["requestedAccessTokenVersion"] = 1
    cli_pre = sage["api"]["preAuthorizedApplications"][0]
    cli_pre["delegatedPermissionIds"] = [extra_scope["id"]]
    extra_permission = {
        "resourceAppId": str(uuid.uuid4()),
        "resourceAccess": [{"id": str(uuid.uuid4()), "type": "Role"}],
    }
    bff["requiredResourceAccess"] += [bff["requiredResourceAccess"][0], extra_permission]
    grant = next(g for g in state["grants"] if g["clientId"] == _sp_of(state, _BFF_APP)["id"])
    grant["scope"] = "Extra Sage.Access Sage.Access"
    principal = {
        **grant,
        "id": str(uuid.uuid4()),
        "consentType": "Principal",
        "principalId": str(uuid.uuid4()),
    }
    wrong_resource = {**grant, "id": str(uuid.uuid4()), "resourceId": str(uuid.uuid4())}
    state["grants"] = [principal, wrong_resource] + state["grants"]
    state["grant_page_size"] = 1
    existing_assignment = {
        "id": str(uuid.uuid4()),
        "principalId": str(uuid.uuid4()),
        "principalType": "User",
        "resourceId": _sp_of(state, _BFF_APP)["id"],
        "appRoleId": str(uuid.uuid4()),
    }
    state["assignments"].append(existing_assignment)
    result, calls, updated = _run_entra(tmp_path, state)
    assert result.returncode == 0, result.stderr
    fixed = _app(updated, _SAGE_APP)
    assert extra_scope in fixed["api"]["oauth2PermissionScopes"]
    assert (
        extra_role in fixed["appRoles"] and extra_pre in fixed["api"]["preAuthorizedApplications"]
    )
    assert fixed["api"]["acceptMappedClaims"] is True
    assert fixed["api"]["requestedAccessTokenVersion"] == 2
    scope_id = next(
        s["id"] for s in fixed["api"]["oauth2PermissionScopes"] if s["value"] == "Sage.Access"
    )
    fixed_cli = next(
        p for p in fixed["api"]["preAuthorizedApplications"] if p["appId"] == cli_pre["appId"]
    )
    assert set(fixed_cli["delegatedPermissionIds"]) == {scope_id, extra_scope["id"]}
    resource_patches = [
        json.loads(calls[i][calls[i].index("--body") + 1])
        for i in _rest_calls(calls, "PATCH", f"/applications/{sage['id']}")
    ]
    assert any(
        "appRoles" in body and "oauth2PermissionScopes" in body.get("api", {})
        for body in resource_patches
    )
    assert any("preAuthorizedApplications" in body.get("api", {}) for body in resource_patches)
    declarations = _app(updated, _BFF_APP)["requiredResourceAccess"]
    assert extra_permission in declarations and len(declarations) == 2
    assert (
        next(g for g in updated["grants"] if g["id"] == grant["id"])["scope"] == "Extra Sage.Access"
    )
    assert principal in updated["grants"] and wrong_resource in updated["grants"]
    assert existing_assignment in updated["assignments"]
    assert updated["assignments"] == state["assignments"]
    assert any("&page=" in arg for c in calls for arg in c), "later-page grant must be read"
    patches = _rest_calls(calls, "PATCH", f"/applications/{bff['id']}")
    assert any(
        "requiredResourceAccess" in calls[i][calls[i].index("--body") + 1] for i in patches
    ), "duplicate declarations must trigger a deduplicating write"


@pytest.mark.parametrize("fault", ["missing-grant", "never-visible", "denied", "malformed"])
def test_entra_readiness_failure_omits_coordinates(tmp_path: Path, fault: str) -> None:
    state = _seed_directory()
    if fault == "missing-grant":
        state["discard_grant_write"] = True
    elif fault == "never-visible":
        state["sp_visibility_delay"] = 1000
    elif fault == "denied":
        state["faults"] = [
            {"contains": ["GET", "/applications/"], "message": "Authorization_RequestDenied"}
        ]
    else:
        state["malformed_application_read"] = True
    result, calls, final = _run_entra(tmp_path, state)
    assert result.returncode != 0 and "param sageAudience" not in result.stdout
    assert "ERROR:" in result.stderr
    if fault in ("missing-grant", "never-visible"):
        assert "deadline" in result.stderr and len(calls) < 100
    else:
        assert len(_rest_calls(calls, "GET", "")) == 1
    if fault == "missing-grant":
        assert len(_rest_calls(calls, "POST", "/oauth2PermissionGrants")) == 1
    else:
        assert not final.get("grants") and not final["assignments"]


@pytest.mark.parametrize(
    "problem", ["duplicate-scope", "override", "duplicate-grant", "unsafe-page"]
)
def test_entra_refuses_ambiguous_or_conflicting_state(
    tmp_path: Path, first_entra_run: Callable[..., tuple], problem: str
) -> None:
    result, _, state = first_entra_run()
    assert result.returncode == 0, result.stderr
    env = {}
    if problem == "duplicate-scope":
        scopes = _app(state, _SAGE_APP)["api"]["oauth2PermissionScopes"]
        scopes.append({**scopes[0], "id": str(uuid.uuid4())})
    elif problem == "override":
        env["ACCESS_SCOPE_ID"] = str(uuid.uuid4())
    elif problem == "duplicate-grant":
        state["grants"].append({**state["grants"][0], "id": str(uuid.uuid4())})
    else:
        state["unsafe_grant_page"] = True
    before = json.loads(json.dumps(state))
    result, _, final = _run_entra(tmp_path, state, env)
    assert result.returncode != 0 and "param sageAudience" not in result.stdout
    assert any(message in result.stderr for message in ("ambiguous", "conflicting", "continuation"))
    assert final["grants"] == before["grants"]
    assert _app(final, _SAGE_APP)["api"] == _app(before, _SAGE_APP)["api"]


def test_entra_restart_after_partial_consent(tmp_path: Path) -> None:
    state = _seed_directory()
    state["faults"] = [
        {
            "contains": ["ad", "app", "list", "displayName eq 'cas-mcp-client'"],
            "message": "Authorization_RequestDenied",
        }
    ]
    failed, _, partial = _run_entra(tmp_path, state, bare_ids=True)
    assert failed.returncode != 0 and len(partial["grants"]) == 1
    assert "param sageAudience" not in failed.stdout
    partial["faults"] = []
    result, _, final = _run_entra(tmp_path, partial, bare_ids=True)
    assert result.returncode == 0, result.stderr
    assert partial["grants"][0] in final["grants"] and len(final["grants"]) == 3
    assert _app(partial, _SAGE_APP) == _app(final, _SAGE_APP)

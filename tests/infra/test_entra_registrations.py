"""Structural and identity-hygiene gate for the Entra app-registration runbook.

Locks the shape of ``docs/process/entra-app-registrations.md`` — the one-time,
hand-run procedure that provisions the three Microsoft Entra app registrations
the cloud authentication model depends on: SAGE as an OAuth resource server, the
CAS backend-for-frontend as a confidential client that calls SAGE with the
signed-in user's delegated token, and the public MCP client as a PKCE public client — and the
single provisioning-group sign-in gate (CAS-ADR-044) both interactive clients
share. The cloud auth model these registrations realize is recorded in
CAS-ADR-042; its concrete binding roster lives in the SAGE Deployment Profile
Bindings steering document.

These checks read the tracked runbook only — they need no Azure tooling and no
live tenant — so they run in the ordinary Python test job alongside the existing
infra scaffolding gate. Like that gate, identity coordinates (subscription,
tenant, client, and application ids) may never be hardcoded: they are resolved at
runtime into shell variables, and the SAGE identifier URI and the BFF redirect
URIs are templated placeholders, never literals.
"""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from typing import Final

import yaml

from sage.config import SageCoreConfig

REPO_ROOT: Final[Path] = Path(__file__).resolve().parents[2]
RUNBOOK: Final[Path] = REPO_ROOT / "docs" / "process" / "entra-app-registrations.md"
BOOTSTRAP: Final[Path] = REPO_ROOT / "deploy" / "bootstrap" / "entra-app-registrations.sh"

# A subscription / tenant / client / application id is a GUID. None of these
# identity coordinates may be hardcoded into the runbook — they arrive resolved
# into shell variables at run time.
_GUID_RE: Final[re.Pattern[str]] = re.compile(
    r"\b[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}\b"
)


def _git_owner() -> str | None:
    """Derive the repository owner from the origin remote, or ``None``.

    Resolved at runtime so this durable surface carries no personal-identity
    literal of its own.
    """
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


def _runbook_text() -> str:
    return RUNBOOK.read_text(encoding="utf-8")


def test_entra_runbook_exists() -> None:
    """The runbook is the shippable, reviewable artifact for the registration
    bootstrap — the procedure exists in the repo even though the directory
    objects are created by a one-time hand run against the tenant.
    """
    assert RUNBOOK.is_file(), "docs/process/entra-app-registrations.md missing"


def test_runbook_records_chosen_approach() -> None:
    """The provisioning approach is on the record: a scripted ``az``/Microsoft
    Graph procedure, with the Microsoft Graph Bicep extension named as the
    alternative that was considered and not adopted.
    """
    text = _runbook_text()
    assert "az ad" in text, "runbook must document the scripted `az ad` procedure"
    assert "Microsoft Graph Bicep extension" in text, (
        "runbook must record the Microsoft Graph Bicep extension as the "
        "alternative that was considered and not adopted"
    )


def test_sage_resource_server_documented() -> None:
    """The SAGE resource-server registration declares an ``api://`` application
    ID URI and exposes OAuth2 permission scopes and app roles, and the scope/role
    design is stated to cover both the REST and MCP surfaces.
    """
    text = _runbook_text()
    assert "api://" in text, "SAGE registration must declare an api:// application ID URI"
    assert "oauth2PermissionScopes" in text, (
        "SAGE registration must expose OAuth2 permission scopes"
    )
    assert "appRoles" in text, "SAGE registration must declare app roles"
    assert "REST" in text and "MCP" in text, (
        "the scope/role design must state coverage of both the REST and MCP surfaces"
    )


def test_runbook_records_v2_access_token_version() -> None:
    """The runbook records that the SAGE app registration is set to access-token
    **v2** (``requestedAccessTokenVersion: 2``), so an operator following it — or a
    re-provision — does not regress the token version APIM and the SAGE backend
    require. Mirrors the codified ``deploy/bootstrap/entra-app-registrations.sh``.
    """
    text = _runbook_text()
    assert "requestedAccessTokenVersion" in text, (
        "runbook must document the requestedAccessTokenVersion setting"
    )
    # Same JSON ``key: 2`` anchor as the bootstrap-script gate, so doc and script
    # cannot drift to documented-but-not-codified (or the reverse).
    assert re.search(r'requestedAccessTokenVersion\\?"\s*:\s*2', text), (
        'runbook must show "requestedAccessTokenVersion": 2 in the SAGE api PATCH body'
    )


#: The term for an OAuth on-behalf-of token exchange, which CAS does not perform.
#: A line may break after either hyphen, carrying a comment marker onto the next.
_ON_BEHALF_OF_RE: Final[re.Pattern[str]] = re.compile(
    r"on-\s*(?:(?:#|//|\*)\s*)?behalf-\s*(?:(?:#|//|\*)\s*)?of|\bOBO\b", re.IGNORECASE
)

#: Tracked trees and files that describe the BFF's SAGE token acquisition.
_BFF_TOKEN_SURFACES: Final[tuple[str, ...]] = (
    "app",
    "deploy",
    "infra",
    "docs/process",
    "docs/fs",
    "tests",
    "pyproject.toml",
)


def test_bff_confidential_client_documented() -> None:
    """The CAS BFF confidential-client registration configures redirect URIs,
    grants the API permission onto the SAGE resource server, and is described by
    the flow the BFF actually runs: an authorization-code sign-in followed by a
    delegated SAGE token for the signed-in user. The BFF performs no
    on-behalf-of exchange, so the runbook must not claim one.
    """
    text = _runbook_text()
    lowered = text.lower()
    assert "redirect" in lowered, "BFF registration must configure redirect URIs"
    assert ("requiredResourceAccess" in text) or ("permission add" in lowered), (
        "BFF registration must grant the API permission onto the SAGE resource server"
    )
    bff_sentences = [
        " ".join(sentence.lower().split())
        for sentence in re.split(r"(?<=[.!?])\s+", text)
        if "bff" in sentence.lower() and "authorization-code" in sentence.lower()
    ]
    intro = [sentence for sentence in bff_sentences if sentence.startswith("- **the cas bff**")]
    assert any("delegated sage token" in sentence for sentence in intro), (
        "the runbook's opening description of the BFF must name the authorization-code "
        "flow and the delegated SAGE token it calls SAGE with"
    )
    assert any(
        "confidential client" in sentence and "client secret or certificate" in sentence
        for sentence in bff_sentences
    ), (
        "runbook must attribute the BFF's confidential-client requirement to the "
        "authorization-code flow it runs"
    )
    assert not _ON_BEHALF_OF_RE.search(text), (
        "runbook must not describe the BFF's SAGE token as an on-behalf-of (OBO) exchange"
    )


def test_no_on_behalf_of_wording_in_bff_surfaces() -> None:
    """No tracked file in these trees uses the on-behalf-of term.

    The BFF signs the user in with the authorization-code flow and then acquires
    a delegated SAGE token silently from its session token cache; nothing in CAS
    performs an on-behalf-of exchange, so the term has no correct use here. This
    module is excluded because it names the term in order to forbid it. The
    substrate manifest is scanned except for its revision history, which records
    past changes in the wording they shipped with.
    """
    listed = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "ls-files", "-z", "--", *_BFF_TOKEN_SURFACES],
        capture_output=True,
        check=True,
    ).stdout.decode("utf-8")
    this_module = Path(__file__).resolve().relative_to(REPO_ROOT).as_posix()
    offenders: list[str] = []
    for relative in filter(None, listed.split("\0")):
        if relative == this_module:
            continue
        try:
            text = (REPO_ROOT / relative).read_text(encoding="utf-8")
        except UnicodeDecodeError, FileNotFoundError:
            continue
        if relative == "docs/fs/manifest.json":
            manifest = json.loads(text)
            manifest.pop("revision_history", None)
            text = json.dumps(manifest, indent=1)
            relative = "docs/fs/manifest.json (outside revision_history)"
        offenders.extend(
            f"{relative}:{text.count(chr(10), 0, match.start()) + 1}"
            for match in _ON_BEHALF_OF_RE.finditer(text)
        )
    assert not offenders, f"on-behalf-of wording, which describes no CAS flow: {offenders}"


def test_runbook_documents_public_client_registration() -> None:
    """The public MCP client registration (auth-code + PKCE, no secret) is on
    the record: the DCR-compatibility facade's role (CAS-ADR-042), its redirect
    URI as a templated placeholder, and its grant of the same delegated
    SAGE.Access scope the BFF holds.
    """
    text = _runbook_text()
    lowered = text.lower()
    assert "pkce" in lowered, "runbook must document the public client's auth-code + PKCE flow"
    assert "public client" in lowered, "runbook must name the registration as a public client"
    assert "no secret" in lowered or "no client secret" in lowered, (
        "runbook must state the public client receives no secret"
    )
    assert "register" in lowered and (
        "dcr" in lowered or "dynamic client registration" in lowered
    ), "runbook must connect the public client to the DCR-compatibility facade"


def test_runbook_documents_provisioning_group() -> None:
    """The single SAGE access-provisioning group (CAS-ADR-044) is on the record,
    with membership churn distinguished from the idempotent, one-time bootstrap.
    """
    text = _runbook_text()
    lowered = text.lower()
    assert "provisioning group" in lowered, (
        "runbook must document the single provisioning group (CAS-ADR-044)"
    )
    assert "ADR-044" in text or "CAS-ADR-044" in text, (
        "runbook must cite CAS-ADR-044 for the provisioning-group decision"
    )
    assert "membership" in lowered, (
        "runbook must note that group-membership add/remove is ongoing operational "
        "churn, distinct from the one-time idempotent bootstrap"
    )


def test_provisioning_group_gates_bff() -> None:
    """The runbook documents the BFF sign-in gate: the provisioning group is
    assigned to the BFF service principal's default-access role, and the
    service principal then requires app-role assignment — the same shape the
    public MCP client's gate uses (CAS-ADR-044).

    Anchored on the codified command and JSON forms, not prose, so the runbook
    and ``deploy/bootstrap/entra-app-registrations.sh`` cannot drift to
    documented-but-not-codified (or the reverse), exactly as the
    ``requestedAccessTokenVersion`` pair is locked.
    """
    text = _runbook_text()
    assert "appRoleAssignedTo" in text, (
        "runbook must show the BFF's group assignment to the default-access role"
    )
    assert re.search(r'appRoleAssignmentRequired\\?"\s*:\s*true', text), (
        'runbook must show "appRoleAssignmentRequired": true in a service-principal PATCH body'
    )
    # The BFF's gate must be documented as assign-before-require: the fail-closed
    # ordering rationale must accompany the BFF section, not just the MCP one.
    assert "fails closed" in text.lower() or "fail closed" in text.lower(), (
        "runbook must state the BFF gate fails closed on an empty provisioning group"
    )


def test_provisioning_users_operational_note() -> None:
    """Membership add/remove is documented as ongoing operational churn, distinct
    from the one-time idempotent bootstrap — onboarding and offboarding are
    directory-group edits, never a script re-run.

    Scoped to the "Provisioning users" subsection so a membership mention
    elsewhere in the runbook cannot satisfy the gate.
    """
    text = _runbook_text()
    match = re.search(
        r"^#{2,3}\s+Provisioning users.*?(?=^#{2,3}\s|\Z)",
        text,
        re.MULTILINE | re.DOTALL,
    )
    assert match, 'runbook must carry a "Provisioning users" subsection'
    section = match.group(0)
    assert "az ad group member add" in section, "the note must show the member-add command"
    assert "az ad group member remove" in section, "the note must show the member-remove command"
    lowered = section.lower()
    assert "one-time" in lowered and "operational" in lowered, (
        "the note must distinguish ongoing operational churn from the one-time bootstrap"
    )
    assert "re-run" in lowered, "the note must state membership edits are not a bootstrap re-run"


def test_uniform_single_issuer_documented() -> None:
    """The runbook states the uniform-authorization model: one Entra issuer, one
    resource-server audience, the same token honored across the REST and MCP
    surfaces.
    """
    text = _runbook_text()
    lowered = text.lower()
    assert "single issuer" in lowered, "runbook must state the single-issuer model"
    assert "uniform" in lowered, "runbook must state authorization is uniform across surfaces"
    assert "REST" in text and "MCP" in text, (
        "the uniform-authorization statement must name both surfaces"
    )


def test_entra_runbook_no_hardcoded_identity() -> None:
    """No subscription/tenant/client/application GUID or repository owner is baked
    into the runbook — identity is resolved at runtime into shell variables.
    """
    text = _runbook_text()
    assert not _GUID_RE.search(text), (
        "runbook hardcodes a GUID; resolve identity into a shell variable instead"
    )
    owner = _git_owner()
    if owner:
        assert owner.lower() not in text.lower(), (
            "runbook hardcodes the repository owner; use a resolved variable"
        )


def test_registration_urls_are_templated() -> None:
    """Every ``api://`` identifier URI and every redirect URI is a placeholder —
    a ``<...>`` or ``${...}`` segment — never a literal host or GUID.

    Redirect-URI templating is scoped to lines that mention a redirect so that
    well-known Microsoft service endpoints (``graph.microsoft.com``,
    ``login.microsoftonline.com``) referenced elsewhere are not falsely flagged.
    """
    text = _runbook_text()

    for match in re.finditer(r"api://(\S+)", text):
        body = match.group(1).rstrip("`\"',.)")
        assert "<" in body or "${" in body, (
            f"api:// identifier URI must be templated, not literal: {match.group(0)!r}"
        )

    for line in text.splitlines():
        if "redirect" not in line.lower():
            continue
        for match in re.finditer(r"https://([^\s/`\"']+)", line):
            host = match.group(1)
            assert "<" in host or "${" in host, (
                f"redirect URI host must be templated, not literal: {match.group(0)!r}"
            )


def _sage_role_member_types(text: str) -> set[str]:
    """The ``allowedMemberTypes`` tokens declared on the ``Sage.ReadWrite`` app role.

    Both the runbook and the script embed the Graph PATCH body as escaped JSON
    inside a shell string, so backslash-escaped quotes are normalised before
    matching. The span stays inside one role object, from the ``"appRoles": [``
    JSON key to ``Sage.ReadWrite`` -- ``allowedMemberTypes`` precedes ``value``
    in the role object -- so an ``allowedMemberTypes`` belonging to some other
    role, or an ``appRoles`` mention in a ``--query`` expression, could never
    satisfy it.
    """
    plain = text.replace('\\"', '"')
    role = re.search(r'"appRoles"\s*:\s*\[\{([^{}]*)"Sage\.ReadWrite"', plain)
    if role is None:
        return set()
    array = re.search(r'"allowedMemberTypes"\s*:\s*\[([^\]]*)\]', role.group(1))
    if array is None:
        return set()
    return set(re.findall(r'"([A-Za-z]+)"', array.group(1)))


def test_sage_role_accepts_application_principals() -> None:
    """The ``Sage.ReadWrite`` app role accepts both user and application principals.

    ``Application`` is what makes the role assignable to a service principal, and
    so what makes a client-credentials token carrying the role obtainable at all.
    The edge advertises ``client_credentials`` in its authorization-server
    metadata (CAS-ADR-042); a tenant whose role admitted users only would leave a
    conformant client attempting a flow the issuer then refuses -- strictly worse
    than never advertising it.

    Asserted against the runbook and the codified script *independently*, never
    as one ``or``-joined claim: the bootstrap is idempotent and re-run whenever
    tenant objects change, so a revert in either file alone would silently
    restore user-only membership while the edge kept advertising the grant.
    """
    # The runbook's literal contract and helper's executable role definition
    # are checked separately; real bootstrap behavior is exercised in deploy tests.
    for path in (BOOTSTRAP.with_name("entra-reconcile.py"), RUNBOOK):
        text = path.read_text(encoding="utf-8")
        if path.suffix == ".py":
            definition = re.search(r'SAGE_ROLE,.*?"allowedMemberTypes": \[([^\]]*)\]', text, re.S)
            member_types = set(re.findall(r'"([A-Za-z]+)"', definition[1])) if definition else set()
        else:
            member_types = _sage_role_member_types(text)
        assert member_types == {"User", "Application"}, (
            f"{path.name}: the Sage.ReadWrite app role must declare allowedMemberTypes "
            '["User", "Application"] -- "Application" is what makes the role '
            "assignable to a service principal, and so what makes the advertised "
            f"client_credentials grant honorable; got {sorted(member_types)!r}"
        )


def test_runbook_gates_sage_resource() -> None:
    """The runbook documents the access-group gate at the SAGE resource itself
    (CAS-ADR-044) -- the group assigned on the SAGE service principal's
    ``appRoleAssignedTo`` collection and ``appRoleAssignmentRequired`` set on
    that same principal -- and ``Sage.Access`` declared admin-consent-only.

    Anchored on the codified command and JSON forms, scoped to the resource-gate
    subsection, so a gate documented only for the two clients cannot satisfy it.
    """
    text = _runbook_text()
    match = re.search(
        r"^#{2,3}\s+Gating the SAGE resource.*?(?=^#{2,3}\s|\Z)",
        text,
        re.MULTILINE | re.DOTALL,
    )
    assert match, 'runbook must carry a "Gating the SAGE resource" subsection'
    section = match.group(0)
    assert "servicePrincipals/${SAGE_SP_ID}/appRoleAssignedTo" in section, (
        "the section must assign the group on the SAGE service principal"
    )
    assert "SAGE_READWRITE_ROLE_ID" in section, "the group must be assigned to Sage.ReadWrite"
    assert re.search(
        r'servicePrincipals/\$\{SAGE_SP_ID\}"[^`]*?appRoleAssignmentRequired\\?"\s*:\s*true',
        section,
        re.DOTALL,
    ), "the section must require assignment on the SAGE service principal"
    plain = text.replace('\\"', '"')
    assert re.search(r'"value"\s*:\s*"Sage\.Access",\s*"type"\s*:\s*"Admin"', plain), (
        'runbook must declare Sage.Access with "type": "Admin"'
    )


def test_runbook_setting_accepts_both_role_names() -> None:
    """The line the rename procedure adds to the template configures both names.

    The operator pastes it into the ``auth:`` block that ``container-apps.bicep``
    renders, so it is read here the way SAGE reads that block.
    """
    fence = re.search(r"^```bicep\n(.*?)^```", _runbook_text(), re.MULTILINE | re.DOTALL)
    assert fence, "the runbook must give the line to add"
    (line,) = fence.group(1).splitlines()
    quoted = re.fullmatch(r"  '(.*)'", line)
    assert quoted, f"the line must be one Bicep string array element: {line!r}"
    template = (REPO_ROOT / "infra" / "modules" / "container-apps.bicep").read_text()
    config_lines = template.split("var sageConfigLines", 1)[1].split("var bffConfigLines", 1)[0]
    block = re.search(r"^  'auth:'\n(?:  '  .*'\n)+", config_lines, re.MULTILINE)
    assert block, "sageConfigLines must render an auth block"
    rendered = re.findall(r"^  '(.*)'$", block.group(0), re.MULTILINE) + [quoted.group(1)]
    config = SageCoreConfig.model_validate(yaml.safe_load("\n".join(rendered)))
    assert config.auth is not None
    assert config.auth.required_roles == ["Sage.ReadWrite", "Sage.Reader"]

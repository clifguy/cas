"""Gate for the identity the scheduled abstraction-model check signs in as.

``deploy/bootstrap/model-catalog-identity.sh`` creates an application whose only
reach is one read action on the regional model catalog, trusted only for the
``model-catalog`` GitHub environment. The script runs here against a small
stateful stand-in for the Azure CLI, so the assertions read the grant a run
leaves behind, and what it refuses to accept, rather than the script's text.
"""

from __future__ import annotations

import copy
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Final

import pytest

REPO_ROOT: Final[Path] = Path(__file__).resolve().parents[2]
SCRIPT: Final[Path] = REPO_ROOT / "deploy" / "bootstrap" / "model-catalog-identity.sh"

_SCOPE: Final[str] = "/subscriptions/sub-1"
_ROLE: Final[str] = "CAS model catalog reader (sub-1)"
_ACTION: Final[str] = "Microsoft.CognitiveServices/locations/models/read"
_SUBJECT: Final[str] = "repo:owner/repo:environment:model-catalog"
_ISSUER: Final[str] = "https://token.actions.githubusercontent.com"

_FAKE_AZ: Final[str] = """
import json, os, sys

path = os.environ["AZURE_STATE"]
state = json.load(open(path))
args = sys.argv[1:]
verb = " ".join(a for a in args[:4] if not a.startswith("-"))


def opt(flag):
    return args[args.index(flag) + 1]


def save(*lines):
    state["writes"].append(args)
    json.dump(state, open(path, "w"))
    emit(*lines)


def emit(*lines):
    for line in lines:
        print(line)


def lagging(rows, counter="lag"):
    if rows and state[counter]:
        state[counter] -= 1
        json.dump(state, open(path, "w"))
        return []
    return rows


def ask(expected):
    # Only the exact query is answered, so an edit to one cannot go unnoticed.
    assert " ".join(opt("--query").split()) == expected, opt("--query")


def join(values):
    return ",".join(values)


SECRETS = "length([passwordCredentials, keyCredentials][])"
SHAPE = (
    "[].join('|', [to_string(length(permissions)), join(',', permissions[0].actions), "
    "join(',', permissions[0].notActions), join(',', permissions[0].dataActions), "
    "join(',', permissions[0].notDataActions), join(',', assignableScopes)])"
)

if verb == "ad app list":
    assert opt("--filter") == "displayName eq 'cas-model-catalog-reader'"
    ask("[].appId")
    emit(*state["apps"])
elif verb == "ad app create":
    state["apps"].append("app-1")
    save("app-1")
elif verb == "ad app show":
    ask(SECRETS)
    emit(state["secrets"])
elif verb == "ad sp show":
    ask(SECRETS)
    emit(state["sp_secrets"])
elif verb == "ad sp list":
    assert opt("--filter") == "appId eq 'app-1'"
    ask("[0].id")
    emit(*state["sps"])
elif verb == "ad sp create":
    state["sps"].append("sp-1")
    save("sp-1")
elif verb == "ad app federated-credential list":
    ask("[].join('|', [subject || '', issuer || '', join(',', audiences || `[]`)])")
    for c in state["credentials"]:
        emit("|".join([c.get("subject", ""), c["issuer"], join(c.get("audiences", []))]))
elif verb == "ad app federated-credential create":
    state["credentials"].append(json.loads(opt("--parameters")))
    save()
elif verb == "role definition list":
    rows = lagging([r for r in state["roles"] if r["Name"] == opt("--name")])
    if opt("--query") == "[0].id":
        emit(*["role-1" for _ in rows[:1]])
    else:
        ask(SHAPE)
        for r in rows:
            parts = [join(r.get(k, [])) for k in ("Actions", "NotActions", "DataActions")]
            parts += [join(r.get("NotDataActions", [])), join(r["AssignableScopes"])]
            emit("|".join([str(r.get("blocks", 1)), *parts]))
elif verb == "role definition create":
    wanted = json.loads(opt("--role-definition"))
    if any(r["Name"] == wanted["Name"] for r in state["roles"]):
        sys.exit("(RoleDefinitionWithSameNameExists) the name is taken")
    state["roles"].append(json.loads(opt("--role-definition")))
    save()
elif verb == "role assignment list":
    assert opt("--subscription") == "sub-1" and "--all" in args
    ask("[?principalId=='sp-1'].join('|', [roleDefinitionName || roleDefinitionId, scope])")
    if state["unresolved"]:
        state["unresolved"] -= 1
        json.dump(state, open(path, "w"))
        emit(*("/defs/r|" + row.split("|")[1] for row in state["assignments"]))
    else:
        emit(*lagging(lagging(state["assignments"]), "assignment_lag"))
elif verb == "role assignment create":
    if state["assign_failures"]:
        state["assign_failures"] -= 1
        json.dump(state, open(path, "w"))
        sys.exit("PrincipalNotFound")
    assert opt("--assignee-object-id") == "sp-1" and opt("--role") == "role-1"
    state["assignments"].append(state["roles"][0]["Name"] + "|" + opt("--scope"))
    save()
else:
    sys.exit("unexpected call: " + " ".join(args))
"""

_EMPTY: Final[dict[str, Any]] = {
    "apps": [],
    "sps": [],
    "secrets": 0,
    "sp_secrets": 0,
    "credentials": [],
    "roles": [],
    "assignments": [],
    "writes": [],
    "lag": 0,
    "assignment_lag": 0,
    "unresolved": 0,
    "assign_failures": 0,
}
_COMPLETE: Final[dict[str, Any]] = {
    **_EMPTY,
    "apps": ["app-1"],
    "sps": ["sp-1"],
    "credentials": [
        {"subject": _SUBJECT, "issuer": _ISSUER, "audiences": ["api://AzureADTokenExchange"]}
    ],
    "roles": [{"Name": _ROLE, "Actions": [_ACTION], "AssignableScopes": [_SCOPE]}],
    "assignments": [f"{_ROLE}|{_SCOPE}"],
}


def _bash_interpreters() -> list[str]:
    """The ``bash`` on PATH, and macOS's bash 3.2 where it exists."""
    return sorted({b for b in (shutil.which("bash"), "/bin/bash") if b and Path(b).exists()})


def _run(
    tmp_path: Path, state: dict[str, Any], bash: str = "bash"
) -> tuple[subprocess.CompletedProcess[str], dict[str, Any]]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    fake = bin_dir / "az"
    fake.write_text(f"#!{sys.executable} -I\n{_FAKE_AZ}", encoding="utf-8")
    fake.chmod(0o755)
    state_path = tmp_path / "state.json"
    state_path.write_text(json.dumps(state), encoding="utf-8")
    result = subprocess.run(
        [bash, str(SCRIPT)],
        env={
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "AZURE_STATE": str(state_path),
            "SUBSCRIPTION_ID": "sub-1",
            "REPO": "owner/repo",
            "MODEL_CATALOG_RETRY_DELAY": "0",
        },
        capture_output=True,
        text=True,
        timeout=60,
    )
    return result, json.loads(state_path.read_text(encoding="utf-8"))


@pytest.mark.parametrize("bash", _bash_interpreters())
def test_first_run_grants_only_the_catalog_read(tmp_path: Path, bash: str) -> None:
    result, state = _run(tmp_path, copy.deepcopy(_EMPTY), bash)

    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines()[-1] == "client id: app-1"
    assert [(c["subject"], c["issuer"]) for c in state["credentials"]] == [(_SUBJECT, _ISSUER)]
    assert state["credentials"][0]["audiences"] == ["api://AzureADTokenExchange"]
    assert len(state["roles"]) == 1
    assert state["roles"][0]["Actions"] == [_ACTION]
    assert state["roles"][0]["NotActions"] == []
    assert state["roles"][0]["AssignableScopes"] == [_SCOPE]
    assert state["assignments"] == [f"{_ROLE}|{_SCOPE}"]


def test_rerun_changes_nothing(tmp_path: Path) -> None:
    result, state = _run(tmp_path, copy.deepcopy(_COMPLETE))

    assert result.returncode == 0, result.stderr
    assert state["writes"] == []


def test_first_run_survives_directory_lag(tmp_path: Path) -> None:
    """A new role that lists late, and a new principal that cannot be assigned
    to at once, are waited for."""
    state = {**copy.deepcopy(_EMPTY), "lag": 2, "assign_failures": 2}
    result, after = _run(tmp_path, state)

    assert result.returncode == 0, result.stderr
    assert after["assignments"] == [f"{_ROLE}|{_SCOPE}"]


def test_a_new_assignment_that_lists_late_is_read_again(tmp_path: Path) -> None:
    result, after = _run(tmp_path, {**copy.deepcopy(_EMPTY), "assignment_lag": 2})

    assert result.returncode == 0, result.stderr
    assert after["assignment_lag"] == 0
    assert [c["subject"] for c in after["credentials"]] == [_SUBJECT]


def test_rerun_survives_a_listing_that_omits_what_exists(tmp_path: Path) -> None:
    """The first listings come back empty, so the role looks absent; creating it
    again collides, and the existing one is checked and kept."""
    state = {**copy.deepcopy(_COMPLETE), "assignments": [], "sps": [], "lag": 2}
    result, after = _run(tmp_path, state)

    assert result.returncode == 0, result.stderr
    assert len(after["roles"]) == 1
    assert after["assignments"] == [f"{_ROLE}|{_SCOPE}"]


def test_an_assignment_whose_role_is_unresolved_is_read_again(tmp_path: Path) -> None:
    result, state = _run(tmp_path, {**copy.deepcopy(_COMPLETE), "unresolved": 2})

    assert result.returncode == 0, result.stderr
    assert state["writes"] == []


def test_a_role_that_never_resolves_is_refused_without_a_write(tmp_path: Path) -> None:
    state = {
        **copy.deepcopy(_COMPLETE),
        "credentials": [],
        "assignments": [f"Unknown|{_SCOPE}/x"],
        "unresolved": 99,
    }
    result, after = _run(tmp_path, state)

    assert result.returncode != 0
    assert f"/defs/r|{_SCOPE}/x" in result.stderr
    assert after["writes"] == []


@pytest.mark.parametrize(
    "hidden",
    [
        {"roles": [{**_COMPLETE["roles"][0], "Actions": ["*"]}], "assignments": [], "sps": []},
        {"roles": [], "assignments": [f"Contributor|{_SCOPE}"]},
    ],
    ids=["wider-role", "foreign-grant"],
)
def test_access_that_first_listed_as_absent_is_never_trusted(
    tmp_path: Path, hidden: dict[str, Any]
) -> None:
    """The first check saw nothing wrong, so the one after creation must."""
    lag = 6 if hidden["assignments"] else 1
    state = {**copy.deepcopy(_COMPLETE), "credentials": [], **copy.deepcopy(hidden), "lag": lag}
    result, after = _run(tmp_path, state)

    assert result.returncode != 0
    assert "expected" in result.stderr
    assert after["credentials"] == []


def test_github_is_trusted_only_after_everything_else_is_settled(tmp_path: Path) -> None:
    _, state = _run(tmp_path, copy.deepcopy(_EMPTY))

    assert state["writes"][-1][:4] == ["ad", "app", "federated-credential", "create"]


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"apps": ["app-1", "app-2"]}, "more than one application"),
        ({"secrets": 1}, "client secret"),
        ({"sp_secrets": 1}, "client secret"),
        ({"credentials": [], "assignments": [f"Contributor|{_SCOPE}"]}, "holds"),
        ({"credentials": [], "roles": [], "assignments": [f"Contributor|{_SCOPE}/x"]}, "holds"),
        ({"credentials": [{**_COMPLETE["credentials"][0], "audiences": ["x"]}]}, "federated"),
        ({"roles": [{**_COMPLETE["roles"][0], "NotActions": ["x"]}]}, "expected"),
        ({"roles": [{**_COMPLETE["roles"][0], "blocks": 2}]}, "expected"),
        ({"roles": [{**_COMPLETE["roles"][0], "AssignableScopes": [_SCOPE, "/"]}]}, "expected"),
        (
            {"credentials": [{"subject": "repo:owner/repo:ref:refs/heads/x", "issuer": _ISSUER}]},
            "federated credentials",
        ),
        (
            {"credentials": [*_COMPLETE["credentials"], {"subject": "other", "issuer": _ISSUER}]},
            "federated credentials",
        ),
        ({"credentials": [{"subject": _SUBJECT, "issuer": "https://x"}]}, "federated credentials"),
        (
            {"roles": [{**_COMPLETE["roles"][0], "Actions": [_ACTION, "*"]}]},
            "expected",
        ),
        (
            {"roles": [{**_COMPLETE["roles"][0], "DataActions": ["*"]}]},
            "expected",
        ),
        ({"assignments": [*_COMPLETE["assignments"], f"Contributor|{_SCOPE}"]}, "holds"),
        ({"assignments": [f"Contributor|{_SCOPE}"]}, "holds"),
    ],
    ids=[
        "two-apps",
        "secret",
        "sp-secret",
        "untrusted-but-wider",
        "untrusted-wider-no-role",
        "audience",
        "not-actions",
        "second-block",
        "wider-scope",
        "branch-subject",
        "extra-subject",
        "issuer",
        "wider-role",
        "data-role",
        "extra-grant",
        "other-grant",
    ],
)
def test_a_wider_identity_is_refused_without_a_write(
    tmp_path: Path, change: dict[str, Any], message: str
) -> None:
    result, state = _run(tmp_path, {**copy.deepcopy(_COMPLETE), **copy.deepcopy(change)})

    assert result.returncode != 0
    assert message in result.stderr
    assert "client id:" not in result.stdout
    assert state["writes"] == []

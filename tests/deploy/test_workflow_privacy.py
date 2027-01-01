"""Behaviour of the command that keeps tenant settings out of public workflow logs."""

from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import sys
import zipfile
from pathlib import Path
from typing import Final

import pytest

from deploy import workflow_privacy as privacy

SCRIPT: Final[Path] = Path(privacy.__file__)
CLIENT: Final[str] = "11111111-1111-4111-8111-111111111111"
SITE: Final[str] = "99999999-9999-4999-8999-999999999999"
REGISTRY: Final[str] = "acrzq2zq3zq4zq5z"
SETTINGS: Final[dict[str, str]] = {
    "AZURE_CLIENT_ID": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
    "ACR_LOGIN_SERVER": f"{REGISTRY}.azurecr.io",
    "SAGE_AUDIENCE": f"api://{CLIENT}",
    "SHAREPOINT_SITE_ID": f"zebra.sharepoint.com,{SITE},{CLIENT}",
    "PREFLIGHT_EXPECTED_VAULTS": "zebra_notes,zebra_plans",
    "ENVIRONMENT_NAME": "zprod",
}


def _run(
    *args: str, env: dict[str, str] | None = None, cwd: Path | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        env={"PATH": os.environ["PATH"], **(env or {})},
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def _masks(result: subprocess.CompletedProcess[str]) -> set[str]:
    return set(re.findall(r"^::add-mask::(.+)$", result.stdout, re.M))


# --------------------------------------------------------------------------- protect


def test_protect_hides_the_parts_the_runner_would_miss() -> None:
    """The runner hides a whole secret; each of these is only part of one."""
    result = _run("protect", env=SETTINGS)
    assert result.returncode == 0, result.stderr
    assert {
        "zebra_notes",
        "zebra_plans",
        "zebra.sharepoint.com",
        SITE,
        CLIENT,
        REGISTRY,
        REGISTRY.removeprefix("acr"),
        "-zprod",
    } <= _masks(result)


@pytest.mark.parametrize("blank", ["", "  "])
def test_protect_refuses_a_blank_setting_by_name_only(blank: str) -> None:
    result = _run("protect", env={**SETTINGS, "ACR_LOGIN_SERVER": blank})
    assert result.returncode == 1
    assert "ACR_LOGIN_SERVER" in result.stderr
    assert not any(value in result.stderr for value in SETTINGS.values())
    assert not _masks(result), "nothing else may run on incomplete settings"


def test_protect_reports_every_blank_setting_at_once() -> None:
    env = {**SETTINGS, "ACR_LOGIN_SERVER": "", "SAGE_AUDIENCE": ""}
    result = _run("protect", env=env)
    assert "ACR_LOGIN_SERVER" in result.stderr and "SAGE_AUDIENCE" in result.stderr


def test_a_setting_may_be_blank_only_when_listed() -> None:
    env = {**SETTINGS, "POSTGRES_AAD_ADMIN_OBJECT_ID": "", "SHAREPOINT_DRIVE_ID": ""}
    listed = {**env, "SETTINGS_LEFT_BLANK": "POSTGRES_AAD_ADMIN_OBJECT_ID, SHAREPOINT_DRIVE_ID"}
    assert _run("protect", env=listed).returncode == 0
    partial = _run("protect", env={**env, "SETTINGS_LEFT_BLANK": "SHAREPOINT_DRIVE_ID"})
    assert partial.returncode == 1
    assert "POSTGRES_AAD_ADMIN_OBJECT_ID" in partial.stderr


@pytest.mark.parametrize("name", ["AZURE_CLIENT_ID", "ACR_LOGIN_SERVER", "NOT_A_SETTING"])
def test_the_blank_list_cannot_excuse_a_setting_every_tenant_needs(name: str) -> None:
    result = _run("protect", env={**SETTINGS, "SETTINGS_LEFT_BLANK": name})
    assert result.returncode == 1
    assert name in result.stderr


def test_foundry_needs_an_organization_even_when_listed_blank() -> None:
    env = {
        **SETTINGS,
        "FOUNDRY_ORGANIZATION_NAME": "",
        "SETTINGS_LEFT_BLANK": "FOUNDRY_ORGANIZATION_NAME",
    }
    assert _run("protect", env={**env, "ABSTRACTION_PROVIDER": "anthropic"}).returncode == 0
    refused = _run("protect", env={**env, "ABSTRACTION_PROVIDER": "foundry"})
    assert refused.returncode == 1
    assert "FOUNDRY_ORGANIZATION_NAME" in refused.stderr


def test_protect_refuses_to_run_without_any_setting() -> None:
    """A step that forgot its environment must not report success."""
    assert _run("protect").returncode == 1


def test_a_part_that_would_damage_the_evidence_line_is_not_hidden() -> None:
    env = {**SETTINGS, "PREFLIGHT_EXPECTED_VAULTS": "cafe,40,evidence,zebra_plans"}
    result = _run("protect", env=env)
    assert result.returncode == 0, result.stderr
    assert not {"cafe", "40", "evidence"} & _masks(result)
    assert "zebra_plans" in _masks(result)
    assert "PREFLIGHT_EXPECTED_VAULTS" in result.stdout
    notices = [line for line in result.stdout.splitlines() if "add-mask" not in line]
    assert "cafe" not in "\n".join(notices) + result.stderr


def test_a_whole_setting_that_would_damage_the_evidence_line_is_refused() -> None:
    """The runner hides a whole secret whatever this command does."""
    result = _run("protect", env={**SETTINGS, "PREFLIGHT_EXPECTED_VAULTS": "40"})
    assert result.returncode == 1
    assert "PREFLIGHT_EXPECTED_VAULTS" in result.stderr


def test_recovery_still_reads_its_evidence_line_after_hiding() -> None:
    commitment = "".join(f"{i % 16:x}" for i in range(0, 64 * 7, 7))
    line = f"Recovery evidence commitment {commitment}"
    env = {**SETTINGS, "PREFLIGHT_EXPECTED_VAULTS": f"{commitment[3:6]},evidence,zebra_plans"}
    for mask in _masks(_run("protect", env=env)):
        line = line.replace(mask, "***")
    assert re.fullmatch(r"Recovery evidence commitment ([a-f0-9]{64})", line)


def test_protect_hides_a_maintenance_request(tmp_path: Path) -> None:
    event = tmp_path / "event.json"
    request = {
        "vault_id": "zeb",
        "target": "zebra_document_id",
        "confirm": "12",
        "reason": "zebra reason",
        "command": "purge_document",
    }
    event.write_text(json.dumps({"inputs": request}))
    result = _run("protect", env={**SETTINGS, "GITHUB_EVENT_PATH": str(event)})
    assert {"zeb", "zebra_document_id", "zebra reason"} <= _masks(result)
    assert not {"12", "purge_document"} & _masks(result)


# ------------------------------------------------------------------------------- run


def _failing_command(text: str, code: int = 7) -> list[str]:
    program = f"import sys; print('zebra stdout'); sys.stderr.write({text!r}); sys.exit({code})"
    return [sys.executable, "-c", program]


def test_run_keeps_output_out_of_the_log(tmp_path: Path) -> None:
    out = tmp_path / "out"
    result = _run("run", "--output", str(out), "--", *_failing_command("", 0))
    assert result.returncode == 0
    assert result.stdout == result.stderr == ""
    assert out.read_text() == "zebra stdout\n"
    assert out.stat().st_mode & 0o077 == 0


def test_run_keeps_a_failure_diagnosable_without_identifiers(tmp_path: Path) -> None:
    error = (
        "infra/main.bicep(12,3) : Error BCP057: The name 'nope' does not exist.\n"
        "ERROR: InvalidTemplateDeployment - The template is not valid. Tracking id "
        f"'{CLIENT}'. Resource '/subscriptions/{SITE}/resourceGroups/zebra-rg/providers/"
        "Microsoft.App/containerApps/ca-sage-zprod' in 'zebra-rg'; server psql-zprod-zq2zq3; "
        "host sage.zebra.example; https://zebra.vault.azure.net/secrets/x; ops@zebra.example; "
        "InstrumentationKey=zebrakey;IngestionEndpoint=https://zebra.example/\n"
    )
    env = {**SETTINGS, "RESOURCE_GROUP_NAME": "zebra-rg", "BASE_DOMAIN": "zebra.example"}
    result = _run("run", "--output", str(tmp_path / "out"), "--", *_failing_command(error), env=env)
    assert result.returncode == 7
    shown = result.stdout + result.stderr
    for kept in (
        "infra/main.bicep(12,3)",
        "BCP057",
        "The name 'nope' does not exist",
        "InvalidTemplateDeployment",
        "Microsoft.App/containerApps",
    ):
        assert kept in shown
    for hidden in (CLIENT, SITE, "zebra", "zprod", "zq2zq3"):
        assert hidden not in shown, hidden


def test_run_reports_a_missing_command(tmp_path: Path) -> None:
    result = _run("run", "--output", str(tmp_path / "out"), "--", "no-such-command-here")
    assert result.returncode == 127


# ------------------------------------------------------------------------------ scan


# The scan asks whether this repository uses a vault's name as a word, so the
# name must appear in no tracked file, this one included.
UNUSED_VAULT = "_".join(("zebra", "unused", "vault"))


@pytest.fixture
def scan_case(tmp_path: Path) -> tuple[Path, Path]:
    values = tmp_path / "values.json"
    values.write_text(
        json.dumps(
            {
                "BASE_DOMAIN": "zebra.example",
                "RESOURCE_GROUP_NAME": "zebra-rg",
                "PREFLIGHT_EXPECTED_VAULTS": [UNUSED_VAULT, "sage"],
            }
        )
    )
    values.chmod(0o600)
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "1_build.txt").write_text("2026-01-01T00:00:00Z ordinary output\n")
    return values, logs


def _scan(values: Path, *paths: Path) -> subprocess.CompletedProcess[str]:
    return _run("scan", "--values", str(values), *map(str, paths), cwd=SCRIPT.parents[1])


def test_scan_passes_a_clean_log_and_says_what_it_proved(scan_case: tuple[Path, Path]) -> None:
    result = _scan(*scan_case)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "control" in result.stdout, "a clean result must state that the planted check passed"


@pytest.mark.parametrize(
    "leak",
    [
        "host sage.zebra.example",
        "HOST SAGE.ZEBRA.EXAMPLE",
        f"vault {UNUSED_VAULT} loaded",
        "%2Fzebra-rg%2F",
    ],
)
def test_scan_names_the_setting_and_never_the_value(
    scan_case: tuple[Path, Path], leak: str
) -> None:
    values, logs = scan_case
    (logs / "2_deploy.txt").write_text(leak)
    result = _scan(values, logs)
    assert result.returncode == 1
    assert re.search(r"BASE_DOMAIN|RESOURCE_GROUP_NAME|PREFLIGHT_EXPECTED_VAULTS", result.stdout)
    assert "zebra" not in (result.stdout + result.stderr).lower()


@pytest.mark.parametrize(
    ("setting", "value", "leak"),
    [
        ("PREFLIGHT_EXPECTED_VAULTS", f"sage, {UNUSED_VAULT}", f"vault {UNUSED_VAULT} loaded"),
        ("ACR_LOGIN_SERVER", f"{REGISTRY}.azurecr.io", f"psql-{REGISTRY[3:]}"),
        ("SHAREPOINT_SITE_ID", f"zebra.sharepoint.com,{SITE},{CLIENT}", f"site {SITE}"),
    ],
)
def test_scan_finds_a_part_of_a_setting_given_as_stored(
    tmp_path: Path, setting: str, value: str, leak: str
) -> None:
    values = tmp_path / "values.json"
    values.write_text(json.dumps({setting: value}))
    values.chmod(0o600)
    log = tmp_path / "log.txt"
    log.write_text("nothing here")
    assert _scan(values, log).returncode == 0
    log.write_text(leak)
    found = _scan(values, log)
    assert found.returncode == 1, found.stdout
    assert leak not in found.stdout


@pytest.mark.parametrize("value", ["zebra.qa\n", "  zebra.qa", ["zebra.qa "]])
def test_scan_ignores_space_around_a_value(tmp_path: Path, value: object) -> None:
    """A value copied from a command ends in a newline that no log repeats."""
    values = tmp_path / "values.json"
    values.write_text(json.dumps({"BASE_DOMAIN": value}))
    values.chmod(0o600)
    log = tmp_path / "log.txt"
    log.write_text("https://sage.zebra.qa/health")
    result = _scan(values, log)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "BASE_DOMAIN" in result.stdout


@pytest.mark.parametrize("blank", ["", "  ", [], ["sage", ""]])
def test_scan_refuses_a_setting_without_a_value(tmp_path: Path, blank: object) -> None:
    """A secret cannot be read back, so a gap in the values file is an easy mistake,
    and a clean result would then say nothing about that setting."""
    values = tmp_path / "values.json"
    values.write_text(json.dumps({"PREFLIGHT_EXPECTED_VAULTS": blank, "BASE_DOMAIN": "zebra.qa"}))
    values.chmod(0o600)
    log = tmp_path / "log.txt"
    log.write_text("nothing here")
    result = _scan(values, log)
    assert result.returncode == 2
    assert "PREFLIGHT_EXPECTED_VAULTS has no value" in result.stderr
    assert "zebra" not in result.stdout + result.stderr


OBJECT_ID = "22222222-2222-4222-8222-222222222222"


def _token(claims: dict[str, str]) -> str:
    body = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"head.{body}.signature"


def _hide_identity(tmp_path: Path, script: str) -> subprocess.CompletedProcess[str]:
    fake = tmp_path / "az"
    fake.write_text(f"#!/bin/sh\n{script}\n")
    fake.chmod(0o755)
    return subprocess.run(
        [sys.executable, str(SCRIPT), "hide-identity"],
        env={"PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}"},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def test_the_signed_in_identity_is_hidden(tmp_path: Path) -> None:
    """A refusal from Azure names the caller's object id, which is no setting."""
    token = _token({"oid": OBJECT_ID})
    result = _hide_identity(tmp_path, f"echo {token}")
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines()[0] == f"::add-mask::{OBJECT_ID}"
    assert token not in result.stdout + result.stderr


@pytest.mark.parametrize(
    "script", ["echo not-a-token", "echo a.e30.c", f"echo {_token({'oid': 'a'})}", "true"]
)
def test_an_unreadable_identity_stops_the_job(tmp_path: Path, script: str) -> None:
    result = _hide_identity(tmp_path, script)
    assert result.returncode == 1
    assert "add-mask" not in result.stdout
    assert "Traceback" not in result.stderr


def test_a_refused_identity_request_shows_a_redacted_reason(tmp_path: Path) -> None:
    result = _hide_identity(tmp_path, f"echo 'AADSTS700024 for {OBJECT_ID}' >&2; exit 1")
    assert result.returncode == 1
    assert "AADSTS700024" in result.stderr and OBJECT_ID not in result.stderr


def test_scan_reads_archives(scan_case: tuple[Path, Path], tmp_path: Path) -> None:
    values, logs = scan_case
    archive = tmp_path / "run.zip"
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as handle:
        handle.writestr("deploy/3_apply.txt", "zebra-rg")
    assert _scan(values, archive).returncode == 1


@pytest.mark.parametrize("damage", ["cut short", "an error reply", "a damaged entry"])
def test_scan_refuses_an_archive_it_cannot_read(
    scan_case: tuple[Path, Path], tmp_path: Path, damage: str
) -> None:
    """A failed download must not read as a clean log."""
    values, logs = scan_case
    archive = logs / "run.zip"
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as handle:
        handle.writestr("deploy/3_apply.txt", "zebra-rg " * 50)
    whole = archive.read_bytes()
    data = whole.index(b"apply.txt") + len("apply.txt")
    archive.write_bytes(
        {
            "cut short": whole[:-30],
            "an error reply": b'{"message": "Not Found"}',
            "a damaged entry": whole[:data] + b"\xff" * 8 + whole[data + 8 :],
        }[damage]
    )
    result = _scan(values, logs)
    assert result.returncode == 2, result.stdout + result.stderr
    assert "run.zip" in result.stderr and "Traceback" not in result.stderr


def test_scan_sends_an_ordinary_word_to_a_person(scan_case: tuple[Path, Path]) -> None:
    """A vault named for a word this repository uses cannot be judged by text."""
    values, logs = scan_case
    (logs / "1_build.txt").write_text("building sage image\n")
    result = _scan(values, logs)
    assert result.returncode == 3
    assert "manual" in result.stdout.lower()


def test_scan_refuses_to_pass_on_nothing(scan_case: tuple[Path, Path], tmp_path: Path) -> None:
    values, _ = scan_case
    empty = tmp_path / "empty"
    empty.mkdir()
    assert _scan(values, empty).returncode == 2
    assert _scan(values, tmp_path / "absent").returncode == 2


def test_scan_refuses_a_values_file_others_can_read(scan_case: tuple[Path, Path]) -> None:
    values, logs = scan_case
    values.chmod(0o644)
    assert _scan(values, logs).returncode == 2


def test_scan_fails_when_its_own_control_finds_nothing(
    scan_case: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    values, logs = scan_case
    monkeypatch.setattr(privacy, "count", lambda *_: 0)
    assert privacy.scan(values, [logs]) == 2

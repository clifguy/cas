"""Tests for the hosted abstraction model pin and the check that keeps it current.

The cloud profile's abstraction model is a single Bicep parameter default. An
undated model id follows updates only within its own generation, so a newer
Haiku never arrives on its own; the scheduled check compares the pin against
Azure's model catalog and fails when a newer Haiku is offered, when the pin is
not offered, or when the pin is close to its published retirement date.

Everything here is offline: the detector is a pure function driven with fixture
offers, and the catalog edge is exercised against a stand-in for the Azure CLI
call. Each detector case is paired with a control so a comparison that compares
nothing cannot pass vacuously.
"""

from __future__ import annotations

import copy
import io
import re
import subprocess
import urllib.error
from datetime import UTC, date, datetime
from email.message import Message
from pathlib import Path
from typing import Any, Final

import pytest
import yaml

from scripts import check_abstraction_model as check
from scripts.check_abstraction_model import Offer, assess, fetch, parse_offers, read_pin

REPO_ROOT: Final[Path] = Path(__file__).resolve().parents[2]
MAIN_BICEP: Final[Path] = REPO_ROOT / "infra" / "main.bicep"
CONTAINER_APPS_BICEP: Final[Path] = REPO_ROOT / "infra" / "modules" / "container-apps.bicep"
WORKFLOW: Final[Path] = REPO_ROOT / ".github" / "workflows" / "abstraction-model-drift.yml"
DEPLOYMENT_DOC: Final[Path] = REPO_ROOT / "docs" / "process" / "azure-deployment.md"

CURRENT_HAIKU: Final[str] = "claude-haiku-5-5"
CATALOG_ENVIRONMENT: Final[str] = "model-catalog"

_TODAY: Final[date] = date(2026, 12, 28)
_OLD_HAIKU = Offer("claude-haiku-4-5", datetime(2025, 10, 31, tzinfo=UTC), date(2027, 2, 22))
_NEW_HAIKU = Offer("claude-haiku-5-5", datetime(2026, 9, 28, tzinfo=UTC), date(2027, 9, 29))
_OFFERS: Final[list[Offer]] = [_NEW_HAIKU, _OLD_HAIKU]


def _bicep(declaration: str) -> str:
    return f"targetScope = 'resourceGroup'\n\n{declaration}\n\nparam other string = 'x'\n"


def _entry(name: str, created: str, retires: str | None, **changes: Any) -> dict[str, Any]:
    """One catalog entry in Azure's shape; ``changes`` replace model fields."""
    model: dict[str, Any] = {
        "format": "Anthropic",
        "name": name,
        "version": "2",
        "lifecycleStatus": "GenerallyAvailable",
        "capabilities": {"chatCompletion": "true", "hostedOn": "azure"},
        "deprecation": {"inference": retires},
        "skus": [
            {
                "name": "GlobalStandard",
                "lifecycleStatus": "GenerallyAvailable",
                "deprecationDate": retires,
            }
        ],
        "systemData": {"createdAt": created},
    }
    model.update(changes)
    return {"kind": "AIServices", "model": model}


_NEW_ENTRY = _entry("claude-haiku-5-5", "2026-09-28T00:00:00Z", "2027-09-29T00:00:00Z")
_OLD_ENTRY = _entry("claude-haiku-4-5", "2025-10-31T00:00:00Z", "2027-02-22T00:00:00Z")


# ---------------------------------------------------------------------------
# The pin itself
# ---------------------------------------------------------------------------


def test_pin_is_the_current_haiku() -> None:
    """B1: the committed default is the current Haiku."""
    assert read_pin(MAIN_BICEP.read_text(encoding="utf-8")) == CURRENT_HAIKU


def test_container_apps_module_declares_no_second_default() -> None:
    """B2: the module requires the value from its caller, so no second default
    can drift from the one ``main.bicep`` declares."""
    text = CONTAINER_APPS_BICEP.read_text(encoding="utf-8")
    declarations = re.findall(r"^\s*param\s+abstractionModel\b(.*)$", text, re.MULTILINE)

    assert len(declarations) == 1, "the module must still declare the parameter"
    assert "=" not in declarations[0], "the module must not carry its own default"


# ---------------------------------------------------------------------------
# read_pin
# ---------------------------------------------------------------------------


def test_read_pin_returns_the_declared_default() -> None:
    """R1 (control): one live declaration yields its value."""
    assert read_pin(_bicep("param abstractionModel string = 'claude-x-1'")) == "claude-x-1"


def test_read_pin_ignores_comments() -> None:
    """R2: a commented-out declaration is not the pin, and a trailing comment
    on the live one does not hide its value."""
    text = _bicep(
        "// param abstractionModel string = 'claude-old'\n"
        "param abstractionModel string = 'claude-new' // the current Haiku"
    )
    assert read_pin(text) == "claude-new"


@pytest.mark.parametrize(
    "declaration",
    [
        "param somethingElse string = 'claude-x-1'",
        "param abstractionModel string",
        "param abstractionModel string = 'a'\nparam abstractionModel string = 'b'",
    ],
    ids=["absent", "no-default", "duplicate"],
)
def test_read_pin_refuses_an_unreadable_pin(declaration: str) -> None:
    """R3: no default or several defaults is an error, never a guess."""
    with pytest.raises(ValueError):
        read_pin(_bicep(declaration))


# ---------------------------------------------------------------------------
# parse_offers -- which catalog entries SAGE could deploy
# ---------------------------------------------------------------------------


def test_parse_reads_a_deployable_haiku() -> None:
    """O1 (control): an Azure-hosted Global Standard Haiku is an offer."""
    assert parse_offers([_NEW_ENTRY]) == [_NEW_HAIKU]


@pytest.mark.parametrize(
    "changes",
    [
        {"name": "claude-opus-9"},
        {"format": "OpenAI"},
        {"capabilities": {"hostedOn": "anthropic"}},
        {"capabilities": None},
        {"skus": [{"name": "DataZoneStandard", "lifecycleStatus": "GenerallyAvailable"}]},
        {"skus": None},
        {"lifecycleStatus": "Preview"},
        {"lifecycleStatus": "Deprecating"},
        {"lifecycleStatus": "Deprecated"},
        {"lifecycleStatus": "Legacy"},
        {"lifecycleStatus": None},
        {"skus": [{"name": "GlobalStandard", "lifecycleStatus": "Deprecated"}]},
        {"skus": [{"name": "GlobalStandard"}]},
    ],
    ids=[
        "family",
        "publisher",
        "host",
        "no-host",
        "sku",
        "no-sku",
        "preview",
        "deprecating",
        "deprecated",
        "legacy",
        "no-status",
        "sku-deprecated",
        "sku-no-status",
    ],
)
def test_parse_skips_what_sage_could_not_deploy(changes: dict[str, Any]) -> None:
    """O2: each condition alone removes an otherwise newer entry."""
    other = _entry("claude-haiku-9", "2030-01-01T00:00:00Z", "2031-01-01T00:00:00Z")
    assert len(parse_offers([_NEW_ENTRY, other])) == 2, "the unchanged entry must count"
    other["model"].update(changes)

    assert parse_offers([_NEW_ENTRY, other]) == [_NEW_HAIKU]


def test_parse_merges_repeated_listings_of_one_model() -> None:
    """O3: a model listed under several kinds or versions is one offer, created
    when first offered and offered until its last version retires."""
    first = _entry("claude-haiku-5-5", "2026-09-28T00:00:00Z", "2027-03-01T00:00:00Z")
    later = _entry("claude-haiku-5-5", "2026-11-01T00:00:00Z", "2027-09-29T00:00:00Z")

    assert parse_offers([later, first]) == [_NEW_HAIKU]
    assert parse_offers([first, later]) == [_NEW_HAIKU]


def test_parse_takes_the_earlier_of_the_two_published_dates() -> None:
    """O4: the sku and the model can publish different dates for one version;
    the first to arrive ends service."""
    entry = copy.deepcopy(_NEW_ENTRY)
    entry["model"]["deprecation"]["inference"] = "2027-05-01T00:00:00Z"
    assert parse_offers([entry])[0].retires_on == date(2027, 5, 1)

    entry = copy.deepcopy(_NEW_ENTRY)
    entry["model"]["skus"][0]["deprecationDate"] = "2027-04-01T00:00:00Z"
    assert parse_offers([entry])[0].retires_on == date(2027, 4, 1)


def test_parse_reports_an_absent_retirement_date_as_none() -> None:
    """O5: no published date is carried as unknown, not as far away."""
    entry = _entry("claude-haiku-5-5", "2026-09-28T00:00:00Z", None)

    assert parse_offers([entry]) == [Offer(CURRENT_HAIKU, _NEW_HAIKU.created_at, None)]


def test_parse_refuses_an_offer_without_a_creation_date() -> None:
    """O6: a deployable Haiku that cannot be ordered is an error, not skipped."""
    entry = _entry("claude-haiku-9", "", "2031-01-01T00:00:00Z", systemData=None)

    with pytest.raises(ValueError, match="claude-haiku-9"):
        parse_offers([_NEW_ENTRY, entry])


# ---------------------------------------------------------------------------
# assess -- the detector
# ---------------------------------------------------------------------------


def test_assess_current_pin_has_no_findings() -> None:
    """D1 (control): the newest Haiku, far from retirement, is clean."""
    assert assess(CURRENT_HAIKU, _OFFERS, _TODAY) == []


def test_assess_older_pin_names_both_ids() -> None:
    """D2: a newer Haiku than the pin is a finding naming both."""
    findings = assess("claude-haiku-4-5", _OFFERS, date(2026, 10, 1))

    assert len(findings) == 1
    assert "claude-haiku-4-5" in findings[0]
    assert CURRENT_HAIKU in findings[0]


def test_assess_orders_by_creation_date_not_list_position() -> None:
    """D3: the newest Haiku is chosen by creation date, not listing order."""
    reordered = [_OLD_HAIKU, _NEW_HAIKU]

    assert assess(CURRENT_HAIKU, reordered, _TODAY) == []
    assert len(assess("claude-haiku-4-5", reordered, date(2026, 10, 1))) == 1


def test_assess_tie_on_creation_date_accepts_either() -> None:
    """D3b: two Haikus created at the same instant are both newest."""
    twin = Offer("claude-haiku-5-5-twin", _NEW_HAIKU.created_at, _NEW_HAIKU.retires_on)

    assert assess(CURRENT_HAIKU, [twin, _NEW_HAIKU, _OLD_HAIKU], _TODAY) == []
    assert assess(CURRENT_HAIKU, [_NEW_HAIKU, twin, _OLD_HAIKU], _TODAY) == []


def test_assess_unoffered_pin_is_a_finding() -> None:
    """D4: a pin the catalog does not offer is retired or mistyped."""
    findings = assess("claude-haiku-3-0", _OFFERS, _TODAY)

    assert len(findings) == 1
    assert "claude-haiku-3-0" in findings[0]


def test_assess_empty_haiku_family_is_a_finding() -> None:
    """D5: a catalog with no deployable Haiku cannot confirm the pin."""
    assert len(assess(CURRENT_HAIKU, [], _TODAY)) == 1


@pytest.mark.parametrize(
    ("today", "alarms"),
    [
        (date(2027, 7, 30), False),  # 61 days
        (date(2027, 7, 31), True),  # 60 days
        (date(2027, 10, 1), True),  # already past
    ],
)
def test_assess_warns_ahead_of_retirement(today: date, alarms: bool) -> None:
    """D6: the finding starts exactly 60 days out and names the date."""
    findings = assess(CURRENT_HAIKU, _OFFERS, today)

    assert bool(findings) is alarms
    if alarms:
        assert "2027-09-29" in findings[0]


def test_assess_unknown_retirement_date_is_a_finding() -> None:
    """D7: without a published date the check cannot warn, so it says so."""
    undated = Offer(CURRENT_HAIKU, _NEW_HAIKU.created_at, None)

    assert len(assess(CURRENT_HAIKU, [undated, _OLD_HAIKU], _TODAY)) == 1


def test_assess_reports_staleness_and_retirement_together() -> None:
    """D8: an old pin near retirement gets both findings in one run."""
    assert len(assess("claude-haiku-4-5", _OFFERS, date(2027, 2, 1))) == 2


# ---------------------------------------------------------------------------
# fetch -- the catalog edge
# ---------------------------------------------------------------------------


def test_fetch_reads_every_page() -> None:
    """F1: the listing is paged; a newer Haiku on a later page must be seen."""
    pages = {
        "first": {"value": [_OLD_ENTRY], "nextLink": "https://management.azure.com/next"},
        "https://management.azure.com/next": {"value": [_NEW_ENTRY]},
    }
    urls: list[str] = []

    def get(url: str) -> dict[str, Any]:
        urls.append(url)
        return pages["first" if len(urls) == 1 else url]

    assert fetch("sub-1", "eastus2", get) == [_OLD_ENTRY, _NEW_ENTRY]
    assert "/subscriptions/sub-1/" in urls[0]
    assert urls[0].endswith("/locations/eastus2/models?api-version=2025-12-01")


@pytest.mark.parametrize("answer", [{}, {"value": None}, {"error": {"code": "Denied"}}])
def test_fetch_refuses_an_answer_without_a_listing(answer: dict[str, Any]) -> None:
    """F2: a response of another shape is an error, not an empty catalog."""
    with pytest.raises(ValueError, match="model catalog"):
        fetch("sub-1", "eastus2", lambda _url: answer)


def test_fetch_refuses_a_next_page_elsewhere() -> None:
    """F3: a page link outside Azure Resource Manager is not followed."""
    with pytest.raises(ValueError, match="page link"):
        fetch("sub-1", "eastus2", lambda _url: {"value": [], "nextLink": "https://example.org/x"})


def test_azure_get_sends_the_cli_token_to_the_catalog(monkeypatch) -> None:
    """F4a: the read is a plain authorized GET, so it needs no subscription to be
    listed for the sign-in."""
    sent: list[Any] = []

    def run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert command[:3] == ["az", "account", "get-access-token"]
        assert command[command.index("--resource") + 1] == "https://management.azure.com/"
        return subprocess.CompletedProcess(command, 0, stdout="tok\n")

    def urlopen(request: Any, timeout: int) -> io.BytesIO:
        sent.append(request)
        return io.BytesIO(b'{"value": []}')

    monkeypatch.setattr(check.subprocess, "run", run)
    monkeypatch.setattr(check.urllib.request, "urlopen", urlopen)

    assert check._azure_get("https://management.azure.com/x") == {"value": []}
    assert sent[0].full_url == "https://management.azure.com/x"
    assert sent[0].get_method() == "GET"
    assert sent[0].get_header("Authorization") == "Bearer tok"


def test_azure_get_raises_when_the_catalog_refuses(monkeypatch) -> None:
    """F4b: a refused read is an error, not an empty answer."""

    def refuse(request: Any, timeout: int) -> Any:
        raise urllib.error.HTTPError(request.full_url, 403, "Forbidden", Message(), None)

    monkeypatch.setattr(
        check.subprocess, "run", lambda c, **_: subprocess.CompletedProcess(c, 0, stdout="tok")
    )
    monkeypatch.setattr(check.urllib.request, "urlopen", refuse)

    with pytest.raises(urllib.error.HTTPError):
        check._azure_get("https://management.azure.com/x")


def test_azure_get_raises_when_the_cli_fails(monkeypatch) -> None:
    """F4: a sign-in failure or a refused read fails the run."""

    def run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert kwargs.get("check") is True
        raise subprocess.CalledProcessError(1, command)

    monkeypatch.setattr(check.subprocess, "run", run)

    with pytest.raises(subprocess.CalledProcessError):
        check._azure_get("https://management.azure.com/x")


# ---------------------------------------------------------------------------
# main -- exit status
# ---------------------------------------------------------------------------


@pytest.fixture
def _run_main(tmp_path: Path, monkeypatch):
    def run(pin: str, *, today: date = _TODAY, extra: tuple[str, ...] = ()) -> int:
        path = tmp_path / "main.bicep"
        path.write_text(_bicep(f"param abstractionModel string = '{pin}'"), encoding="utf-8")
        monkeypatch.setattr(check, "_azure_get", lambda _u: {"value": [_NEW_ENTRY, _OLD_ENTRY]})
        monkeypatch.setattr(check, "_today", lambda: today)
        coordinates = extra or ("--subscription", "sub-1", "--location", "eastus2")
        return check.main(["--bicep", str(path), *coordinates])

    return run


def test_main_exits_zero_when_current(_run_main) -> None:
    """M1 (control): a current pin exits 0."""
    assert _run_main(CURRENT_HAIKU) == 0


def test_main_exits_one_for_each_condition(_run_main) -> None:
    """M2: an older, an unoffered and a retiring pin each exit 1."""
    assert _run_main("claude-haiku-4-5") == 1
    assert _run_main("claude-haiku-3-0") == 1
    assert _run_main(CURRENT_HAIKU, today=date(2027, 9, 1)) == 1


@pytest.mark.parametrize(
    "coordinates",
    [("--subscription", "", "--location", "eastus2"), ("--subscription", "s", "--location", "")],
    ids=["subscription", "location"],
)
def test_main_refuses_an_empty_coordinate(_run_main, coordinates: tuple[str, ...]) -> None:
    """M3: an unset workflow variable arrives as an empty string; the run fails
    rather than querying something else."""
    with pytest.raises(SystemExit) as caught:
        _run_main(CURRENT_HAIKU, extra=coordinates)
    assert caught.value.code == 2


# ---------------------------------------------------------------------------
# The scheduled workflow
# ---------------------------------------------------------------------------


def _workflow() -> dict:
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))


def _on_block(workflow: dict) -> dict:
    """PyYAML reads a bare ``on:`` key as the boolean ``True``."""
    block = workflow.get(True)
    if block is None:
        block = workflow.get("on")
    return block or {}


def test_workflow_runs_on_schedule_and_dispatch_only() -> None:
    """W1: a daily schedule plus manual dispatch, and never on pull requests,
    which cannot use the environment and could collide with a required check."""
    on = _on_block(_workflow())

    assert "workflow_dispatch" in on
    assert any("cron" in entry for entry in on.get("schedule") or [])
    assert "pull_request" not in on
    assert "push" not in on


def test_workflow_least_privilege_permissions() -> None:
    """W2: only the job that signs in may mint a federated token."""
    workflow = _workflow()

    assert workflow.get("permissions") == {"contents": "read"}
    assert workflow["jobs"]["compare"]["permissions"] == {"contents": "read", "id-token": "write"}
    assert "permissions" not in workflow["jobs"]["versions"]


def test_workflow_signs_in_as_the_catalog_identity_without_a_secret() -> None:
    """W3: the job binds the catalog environment, never a tenant's, and signs in
    before the check runs. Its identifiers are hidden from the log, and no
    stored credential is read."""
    workflow = _workflow()
    job = workflow["jobs"]["compare"]
    assert job["environment"] == CATALOG_ENVIRONMENT
    assert set(re.findall(r"secrets\.(\w+)", str(workflow))) == {
        "AZURE_CLIENT_ID",
        "AZURE_TENANT_ID",
        "AZURE_SUBSCRIPTION_ID",
    }

    steps = job["steps"]
    login = [i for i, s in enumerate(steps) if str(s.get("uses", "")).startswith("azure/login@")]
    runs = [i for i, s in enumerate(steps) if "scripts.check_abstraction_model" in s.get("run", "")]
    assert len(login) == 1 and len(runs) == 1
    assert login[0] < runs[0]
    assert steps[login[0]]["with"] == {
        "client-id": "${{ secrets.AZURE_CLIENT_ID }}",
        "tenant-id": "${{ secrets.AZURE_TENANT_ID }}",
        "allow-no-subscriptions": True,
    }
    assert steps[runs[0]]["env"] == {
        "CATALOG_SUBSCRIPTION_ID": "${{ secrets.AZURE_SUBSCRIPTION_ID }}",
        "CATALOG_LOCATION": "${{ vars.LOCATION }}",
    }


def test_workflow_cannot_pass_without_the_check() -> None:
    """W4: nothing swallows the check's exit status or skips it."""
    job = _workflow()["jobs"]["compare"]
    runs = [s["run"] for s in job["steps"] if "scripts.check_abstraction_model" in s.get("run", "")]

    assert [" ".join(r.split()) for r in runs] == [
        ".venv/bin/python -m scripts.check_abstraction_model "
        '--subscription "$CATALOG_SUBSCRIPTION_ID" --location "$CATALOG_LOCATION"'
    ]
    for part in (job, *job["steps"]):
        assert "continue-on-error" not in part
        assert "if" not in part


# ---------------------------------------------------------------------------
# The deployment guide describes the check
# ---------------------------------------------------------------------------


def test_deployment_guide_names_the_check_and_its_identity() -> None:
    """P1: the next person bumping the pin can see what verifies it and what
    it needs."""
    text = DEPLOYMENT_DOC.read_text(encoding="utf-8")

    assert WORKFLOW.name in text
    assert "deploy/bootstrap/model-catalog-identity.sh" in text
    assert f"`{CATALOG_ENVIRONMENT}`" in text
    assert "abstractionModel" in text
    assert "ANTHROPIC_MODELS_API_KEY" not in text

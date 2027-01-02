"""Scheduled deletion must arm, export and verify against what Azure really returns.

Azure Automation stores a schedule's start to the minute and may return a
parameter name in another case. The simulated cloud reproduces both.
"""

import copy
import hashlib
import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from deploy import performance_trial as trial
from tests.deploy.test_performance_canary import canary, command_setup

IDENTITY = "Microsoft.ManagedIdentity/userAssignedIdentities"
ACCOUNT = "Microsoft.Automation/automationAccounts"
STORAGE = "Microsoft.Storage/storageAccounts"
RUNBOOK = ACCOUNT + "/runbooks"


def write_spec(tmp_path, window_seconds):
    spec = canary()
    spec["limits"]["window_seconds"] = window_seconds
    del spec["created_at"], spec["expires_at"]
    path = tmp_path / "spec.json"
    path.write_text(json.dumps(spec))
    return path, hashlib.sha256(path.read_bytes()).hexdigest()


def freeze_clock(monkeypatch, now):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now

    monkeypatch.setattr(trial, "datetime", Clock)


def alter_response(monkeypatch, cloud, marker, change):
    """Pass every call through, changing only what Azure reports for one resource."""
    real = cloud.arm

    def arm(method, path, **kwargs):
        response = real(method, path, **kwargs)
        if method == "GET" and marker in path:
            body = response.json()
            change(body["properties"])
            return httpx.Response(200, json=body)
        return response

    monkeypatch.setattr(cloud, "arm", arm)


def change_value(parameters):
    parameters["TrialGroup"] += "-other"


def change_value_case(parameters):
    parameters["TrialGroup"] = parameters["TrialGroup"].upper()


def drop_parameter(parameters):
    del parameters["ExpiresAt"]


def add_parameter(parameters):
    parameters["Force"] = "true"


def repeat_parameter(parameters):
    parameters["runid"] = parameters["RunID"]


PARAMETER_DRIFT = [
    change_value,
    change_value_case,
    drop_parameter,
    add_parameter,
    repeat_parameter,
]


def test_expiry_is_a_whole_minute_inside_the_approved_window(tmp_path, monkeypatch):
    now = datetime(2027, 1, 1, 18, 33, 50, 817491, tzinfo=UTC)
    freeze_clock(monkeypatch, now)
    plan = trial.load_spec(*write_spec(tmp_path, 3600), materialize=True)
    assert trial.utc(plan["created_at"]) == now
    assert trial.utc(plan["expires_at"]) == datetime(2027, 1, 1, 19, 33, tzinfo=UTC)


def test_window_that_does_not_reach_the_next_minute_is_refused(tmp_path, monkeypatch):
    freeze_clock(monkeypatch, datetime(2027, 1, 1, 18, 33, 10, tzinfo=UTC))
    with pytest.raises(ValueError, match="expired, future or overlong"):
        trial.load_spec(*write_spec(tmp_path, 30), materialize=True)


def test_scheduled_deletion_never_starts_before_the_expiry_it_enforces(tmp_path, monkeypatch):
    _, cloud, out, invoke = command_setup(tmp_path, monkeypatch, expiry_only=True)
    assert invoke("run") == 0
    receipt = json.loads((out / "expiry-receipt.json").read_text())
    schedule = cloud.arm("GET", receipt["schedule"]).json()["properties"]
    started = schedule["startTime"]
    enforced = cloud.arm("GET", receipt["link"]).json()["properties"]["parameters"]["ExpiresAt"]
    groups = cloud.base.groups
    tagged = {
        groups[cloud.plan[key]]["tags"]["expiresAt"]
        for key in ("resource_group", "controller_group")
    }
    # The script compares the tag text exactly, so the strings must agree too.
    assert tagged == {enforced} == {receipt["expires_at"]}
    assert trial.utc(started) == trial.utc(enforced)
    assert schedule["frequency"] == "OneTime"


def test_schedule_is_armed_to_delete_exactly_this_trial(tmp_path, monkeypatch):
    plan, cloud, out, invoke = command_setup(tmp_path, monkeypatch, expiry_only=True)
    assert invoke("run") == 0
    receipt = json.loads((out / "expiry-receipt.json").read_text())
    # Read the request itself: the code's own check only compares Azure's reply with it.
    assert cloud.rows[receipt["link"]]["properties"] == {
        "schedule": {"name": "expiry"},
        "runbook": {"name": "expire"},
        "parameters": {
            "SubscriptionId": plan["subscription_id"],
            "TrialGroup": "rg-ingest-perf-" + plan["run_id"],
            "RunId": plan["run_id"],
            "ExpiresAt": cloud.plan["expires_at"],
            "Action": "Expire",
        },
    }


@pytest.mark.parametrize("drift", PARAMETER_DRIFT)
def test_schedule_with_other_parameters_is_not_armed(tmp_path, monkeypatch, drift):
    _, cloud, out, invoke = command_setup(tmp_path, monkeypatch, expiry_only=True)
    alter_response(monkeypatch, cloud, "/jobSchedules/", lambda p: drift(p["parameters"]))
    with pytest.raises(RuntimeError, match="independent expiry is not enabled"):
        invoke("run")
    assert not (out / "expiry-receipt.json").exists()


@pytest.mark.parametrize(
    ("marker", "change"),
    [
        ("/schedules/", {"isEnabled": False}),
        ("/schedules/", {"startTime": "2027-01-01T00:00:00+00:00"}),
        ("/jobSchedules/", {"runbook": {"name": "other"}}),
    ],
    ids=["disabled", "other-start", "other-runbook"],
)
def test_schedule_that_would_not_delete_this_trial_is_not_armed(
    tmp_path, monkeypatch, marker, change
):
    _, cloud, out, invoke = command_setup(tmp_path, monkeypatch, expiry_only=True)
    alter_response(monkeypatch, cloud, marker, lambda p: p.update(change))
    with pytest.raises(RuntimeError, match="independent expiry is not enabled"):
        invoke("run")
    assert not (out / "expiry-receipt.json").exists()


def test_finished_rehearsal_is_accepted_with_azures_parameter_spelling(tmp_path, monkeypatch):
    _, cloud, _, _ = command_setup(tmp_path, monkeypatch)
    proof = trial.verify_expiry_rehearsal(cloud.plan, cloud, cloud)
    assert proof["proof"] == cloud.plan["expiry_proof"]


@pytest.mark.parametrize("drift", PARAMETER_DRIFT)
def test_finished_rehearsal_with_other_parameters_proves_nothing(tmp_path, monkeypatch, drift):
    _, cloud, _, _ = command_setup(tmp_path, monkeypatch)
    alter_response(monkeypatch, cloud, "/jobs/", lambda p: drift(p["parameters"]))
    with pytest.raises(ValueError, match="does not prove exact deletion"):
        trial.verify_expiry_rehearsal(cloud.plan, cloud, cloud)


@pytest.mark.parametrize(
    "change",
    [{"status": "Failed"}, {"runbook": {"name": "other"}}],
    ids=["failed", "other-runbook"],
)
def test_rehearsal_job_that_did_not_finish_the_cleanup_proves_nothing(
    tmp_path, monkeypatch, change
):
    _, cloud, _, _ = command_setup(tmp_path, monkeypatch)
    alter_response(monkeypatch, cloud, "/jobs/", lambda p: p.update(change))
    with pytest.raises(ValueError, match="does not prove exact deletion"):
        trial.verify_expiry_rehearsal(cloud.plan, cloud, cloud)


def test_finished_rehearsal_without_parameters_proves_nothing(tmp_path, monkeypatch):
    _, cloud, _, _ = command_setup(tmp_path, monkeypatch)
    alter_response(monkeypatch, cloud, "/jobs/", lambda p: p.update(parameters=None))
    with pytest.raises(ValueError, match="does not prove exact deletion"):
        trial.verify_expiry_rehearsal(cloud.plan, cloud, cloud)


def rehearsal_reporting(cloud, outcome, *, group_exists):
    """Verify a finished rehearsal whose job printed this outcome."""

    class Rest:
        @staticmethod
        def arm(method, path, **kwargs):
            if path.endswith("/output"):
                return httpx.Response(200, text=json.dumps({"outcome": outcome}) + "\n")
            return cloud.arm(method, path, **kwargs)

    def az(*args):
        assert args[:2] == ("group", "exists")
        assert args[args.index("-n") + 1] == "rg-ingest-perf-prior"
        return group_exists

    return trial.verify_expiry_rehearsal(cloud.plan, az, Rest)


@pytest.mark.parametrize("outcome", ["deleted", "deletion_accepted_access_ended"])
def test_rehearsal_needs_the_group_confirmed_absent(tmp_path, monkeypatch, outcome):
    _, cloud, _, _ = command_setup(tmp_path, monkeypatch)
    proof = rehearsal_reporting(cloud, outcome, group_exists=False)
    assert proof["proof"] == cloud.plan["expiry_proof"]
    with pytest.raises(ValueError, match="group remains present"):
        rehearsal_reporting(cloud, outcome, group_exists=True)


@pytest.mark.parametrize("outcome", ["already_absent", "owned", None])
def test_rehearsal_that_deleted_nothing_proves_nothing(tmp_path, monkeypatch, outcome):
    _, cloud, _, _ = command_setup(tmp_path, monkeypatch)
    with pytest.raises(ValueError, match="lacks an accepted deletion"):
        rehearsal_reporting(cloud, outcome, group_exists=False)


def test_armed_rehearsal_exports_and_is_cleaned_up_after_scheduled_deletion(tmp_path, monkeypatch):
    _, cloud, out, invoke = command_setup(tmp_path, monkeypatch, expiry_only=True)
    invoke("run")
    assert invoke("export") == 0
    receipt = json.loads((out / "export-receipt.json").read_text())
    assert receipt["foundation_only"]
    snapshot = json.loads((out / receipt["files"][0]["path"]).read_text())
    assert [[row["type"] for row in group["resources"]] for group in snapshot["inventories"]] == [
        [IDENTITY],
        [ACCOUNT, STORAGE, RUNBOOK],
    ]

    # The schedule deletes the trial group and leaves the controller.
    cloud.base.groups.pop(cloud.plan["resource_group"])
    freeze_clock(monkeypatch, trial.utc(cloud.plan["expires_at"]) + timedelta(minutes=5))
    assert invoke("export") == 0
    digest = hashlib.sha256((out / "export-receipt.json").read_bytes()).hexdigest()
    assert invoke("cleanup", "--export-receipt-sha256", digest) == 0
    assert cloud.base.groups == {}


def test_export_ignores_the_case_of_the_runbook_id(tmp_path, monkeypatch):
    _, cloud, _, invoke = command_setup(tmp_path, monkeypatch, expiry_only=True)
    invoke("run")
    runbook = published_runbook(cloud)
    runbook["id"] = runbook["id"].replace("/resourceGroups/rg-", "/resourcegroups/RG-")
    assert invoke("export") == 0


def published_runbook(cloud):
    resources = cloud.base.resources[cloud.plan["controller_group"]]
    return next(row for row in resources if row["type"] == RUNBOOK)


def other_name(row):
    row["id"] += "-other"


def other_account(row):
    row["id"] = row["id"].replace("/aa-perf-", "/aa-other-")


def other_type(row):
    row["type"] = "Microsoft.Compute/virtualMachines"


@pytest.mark.parametrize("change", [other_name, other_account, other_type])
def test_export_refuses_anything_but_the_cleanup_runbook(tmp_path, monkeypatch, change):
    _, cloud, out, invoke = command_setup(tmp_path, monkeypatch, expiry_only=True)
    invoke("run")
    change(published_runbook(cloud))
    with pytest.raises(ValueError, match="nonempty measurement foundation"):
        invoke("export")
    assert not (out / "export-receipt.json").exists()


def test_export_refuses_a_runbook_in_the_trial_group(tmp_path, monkeypatch):
    _, cloud, out, invoke = command_setup(tmp_path, monkeypatch, expiry_only=True)
    invoke("run")
    stray = copy.deepcopy(published_runbook(cloud))
    stray["id"] = stray["id"].replace(cloud.plan["controller_group"], cloud.plan["resource_group"])
    cloud.base.resources[cloud.plan["resource_group"]].append(stray)
    with pytest.raises(ValueError, match="nonempty measurement foundation"):
        invoke("export")
    assert not (out / "export-receipt.json").exists()

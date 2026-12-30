"""The hosted evaluation template: what it grants, where it runs, what it leaves alone.

The checks read the compiled template, so they see what a deployment would create
rather than how the source is written.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any, Final

import pytest

from tests.helpers.bicep import UNAVAILABLE_REASON, bicep_command, bicep_unavailable

REPO_ROOT: Final[Path] = Path(__file__).resolve().parents[2]
INFRA: Final[Path] = REPO_ROOT / "infra"

_BLOB_CONTRIBUTOR: Final[str] = "ba92f5b4-2d11-453d-a403-e96b0029c9fe"
_ACR_PULL: Final[str] = "7f951dda-4ed3-4680-a7ca-43fe172d538d"

pytestmark = pytest.mark.skipif(bicep_unavailable(), reason=UNAVAILABLE_REASON)


def _compile(source: Path, folder: Path) -> dict[str, Any]:
    outfile = folder / "template.json"
    command = bicep_command("build", source, outfile)
    assert command is not None
    done = subprocess.run(command, capture_output=True, text=True, check=False)
    assert done.returncode == 0, done.stderr
    return json.loads(outfile.read_text())


def _resources(template: dict[str, Any]) -> list[dict[str, Any]]:
    """Every resource a template creates, including those inside its modules."""
    declared = template["resources"]
    found = []
    for resource in declared.values() if isinstance(declared, dict) else declared:
        if resource.get("existing"):
            continue
        if resource["type"] == "Microsoft.Resources/deployments":
            found += _resources(resource["properties"]["template"])
        else:
            found.append(resource)
    return found


def _only(resources: list[dict[str, Any]], kind: str) -> dict[str, Any]:
    (found,) = [r for r in resources if r["type"] == kind]
    return found


@pytest.fixture(scope="module")
def evaluation(tmp_path_factory: pytest.TempPathFactory) -> list[dict[str, Any]]:
    return _resources(_compile(INFRA / "evaluation.bicep", tmp_path_factory.mktemp("evaluation")))


@pytest.fixture(scope="module")
def production(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    return _compile(INFRA / "main.bicep", tmp_path_factory.mktemp("main"))


def test_creates_only_the_evaluation_stack(evaluation: list[dict[str, Any]]) -> None:
    assert sorted(r["type"] for r in evaluation) == [
        "Microsoft.App/jobs",
        "Microsoft.Authorization/roleAssignments",
        "Microsoft.Authorization/roleAssignments",
        "Microsoft.ManagedIdentity/userAssignedIdentities",
        "Microsoft.Network/privateDnsZones",
        "Microsoft.Network/privateDnsZones/virtualNetworkLinks",
        "Microsoft.Network/privateEndpoints",
        "Microsoft.Network/privateEndpoints/privateDnsZoneGroups",
    ]


def test_grants_only_image_pull_and_the_evidence_container(
    evaluation: list[dict[str, Any]],
) -> None:
    grants = [r for r in evaluation if r["type"] == "Microsoft.Authorization/roleAssignments"]
    roles = {_BLOB_CONTRIBUTOR: "blobServices/containers", _ACR_PULL: "ContainerRegistry"}
    for role, scope in roles.items():
        variable = "blobContributorRoleId" if role == _BLOB_CONTRIBUTOR else "acrPullRoleId"
        (grant,) = [g for g in grants if variable in json.dumps(g)]
        assert scope in grant["scope"], grant["scope"]
        assert grant["properties"]["principalType"] == "ServicePrincipal"
    assert len(grants) == 2


def test_role_ids_are_the_intended_builtins() -> None:
    evaluation = (INFRA / "evaluation.bicep").read_text()
    pull = (INFRA / "modules" / "evaluation-image-access.bicep").read_text()
    assert f"blobContributorRoleId = '{_BLOB_CONTRIBUTOR}'" in evaluation
    assert f"acrPullRoleId = '{_ACR_PULL}'" in pull


def test_job_runs_once_by_hand_as_its_own_identity(evaluation: list[dict[str, Any]]) -> None:
    job = _only(evaluation, "Microsoft.App/jobs")
    configuration = job["properties"]["configuration"]
    assert configuration["triggerType"] == "Manual"
    assert configuration["replicaRetryLimit"] == 0
    assert configuration["manualTriggerConfig"] == {"parallelism": 1, "replicaCompletionCount": 1}
    (identity,) = job["identity"]["userAssignedIdentities"]
    assert "id-sage-eval-" in identity
    (registry,) = configuration["registries"]
    assert "id-sage-eval-" in registry["identity"]
    assert "secrets" not in configuration


def test_job_names_no_input_and_no_database(evaluation: list[dict[str, Any]]) -> None:
    """As deployed the job must refuse to run, and must not reveal its source."""
    (container,) = _only(evaluation, "Microsoft.App/jobs")["properties"]["template"]["containers"]
    assert [e["name"] for e in container["env"]] == [
        "AZURE_CLIENT_ID",
        "EVALUATION_CONTAINER_URL",
        "EVALUATION_SECONDS",
    ]
    assert "@{1}" in container["image"], "the image must be pinned by digest"


def test_the_run_is_stopped_before_the_platform_stops_the_job(
    evaluation: list[dict[str, Any]],
) -> None:
    job = _only(evaluation, "Microsoft.App/jobs")
    assert job["properties"]["configuration"]["replicaTimeout"] == "[parameters('timeoutSeconds')]"
    (container,) = job["properties"]["template"]["containers"]
    seconds = {e["name"]: e["value"] for e in container["env"]}["EVALUATION_SECONDS"]
    assert seconds == "[string(sub(parameters('timeoutSeconds'), 600))]"


def test_other_private_blob_names_keep_resolving(evaluation: list[dict[str, Any]]) -> None:
    link = _only(evaluation, "Microsoft.Network/privateDnsZones/virtualNetworkLinks")
    assert link["properties"]["resolutionPolicy"] == "NxDomainRedirect"
    assert link["properties"]["registrationEnabled"] is False


def test_endpoint_serves_only_blobs(evaluation: list[dict[str, Any]]) -> None:
    endpoint = _only(evaluation, "Microsoft.Network/privateEndpoints")
    (connection,) = endpoint["properties"]["privateLinkServiceConnections"]
    assert connection["properties"]["groupIds"] == ["blob"]
    assert "private-endpoints" in json.dumps(endpoint["properties"]["subnet"])


def test_production_creates_none_of_it_but_keeps_the_subnet(production: dict[str, Any]) -> None:
    resources = _resources(production)
    types = {r["type"] for r in resources}
    assert "Microsoft.App/jobs" in types
    assert "Microsoft.Network/privateEndpoints" not in types
    assert "sage-eval" not in json.dumps(resources)
    network = _only(resources, "Microsoft.Network/virtualNetworks")
    subnets = network["properties"]["subnets"]
    # Other modules read the first two by position.
    assert [s["name"] for s in subnets] == ["aca-infra", "postgres", "private-endpoints"]
    assert "delegations" not in subnets[2]["properties"]

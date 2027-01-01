"""The Foundry route of the hosted abstraction provider (CAS-ADR-042).

Read from the compiled template, so the assertions concern what Azure would be
asked to create rather than how the source spells it. Whether the subscription
is admitted to the model, and whether it answers, only a deployment shows.
"""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from typing import Any, Final

import pytest
import yaml

from tests.helpers.bicep import UNAVAILABLE_REASON, bicep_command, bicep_unavailable

REPO_ROOT: Final[Path] = Path(__file__).resolve().parents[2]
INFRA: Final[Path] = REPO_ROOT / "infra"
_INVOKE_ROLE: Final[str] = "a97b65f3-24c7-4388-baec-2e87135dc908"
_PARAMS: Final[dict[str, str]] = {
    "abstractionProvider": "ABSTRACTION_PROVIDER",
    "foundryOrganizationName": "FOUNDRY_ORGANIZATION_NAME",
    "foundryCountryCode": "FOUNDRY_COUNTRY_CODE",
    "foundryIndustry": "FOUNDRY_INDUSTRY",
    "foundryCapacity": "FOUNDRY_CAPACITY",
}

needs_bicep = pytest.mark.skipif(bicep_unavailable(), reason=UNAVAILABLE_REASON)


@pytest.fixture(scope="module")
def template(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    out = tmp_path_factory.mktemp("bicep") / "main.json"
    command = bicep_command("build", INFRA / "main.bicep", out)
    assert command is not None
    done = subprocess.run(command, capture_output=True, text=True, timeout=180)
    assert done.returncode == 0, done.stderr
    return json.loads(out.read_text())


def _resources(template: dict[str, Any]) -> list[dict[str, Any]]:
    found = template["resources"]
    return list(found.values()) if isinstance(found, dict) else found


def _module(template: dict[str, Any], name: str) -> dict[str, Any]:
    return next(r for r in _resources(template) if r["name"] == name)


def _foundry(template: dict[str, Any]) -> dict[str, dict[str, Any]]:
    inner = _resources(_module(template, "foundry")["properties"]["template"])
    return {resource["type"]: resource for resource in inner}


@needs_bicep
def test_nothing_is_created_unless_the_route_is_selected(template: dict[str, Any]) -> None:
    provider = template["parameters"]["abstractionProvider"]

    assert provider["defaultValue"] == "anthropic"
    assert provider["allowedValues"] == ["anthropic", "foundry"]
    assert _module(template, "foundry")["condition"] == "[variables('useFoundry')]"
    assert template["variables"]["useFoundry"] == (
        "[equals(parameters('abstractionProvider'), 'foundry')]"
    )
    outside = [r for r in _resources(template) if r["name"] != "foundry"]
    assert "Microsoft.CognitiveServices" not in json.dumps(outside)


@needs_bicep
def test_the_resource_accepts_no_key(template: dict[str, Any]) -> None:
    account = _foundry(template)["Microsoft.CognitiveServices/accounts"]

    assert account["kind"] == "AIServices"
    assert account["properties"]["disableLocalAuth"] is True
    assert "customSubDomainName" in account["properties"]


@needs_bicep
def test_the_deployment_serves_the_pinned_model_on_azure(template: dict[str, Any]) -> None:
    deployment = _foundry(template)["Microsoft.CognitiveServices/accounts/deployments"]
    inner = _module(template, "foundry")["properties"]["template"]["parameters"]

    assert deployment["sku"]["name"] == "GlobalStandard"
    assert deployment["properties"]["model"] == {
        "format": "Anthropic",
        "name": "[parameters('abstractionModel')]",
        "version": "[parameters('modelVersion')]",
    }
    assert inner["modelVersion"]["defaultValue"] == "2"
    assert set(deployment["properties"]["modelProviderData"]) == {
        "organizationName",
        "countryCode",
        "industry",
    }


@needs_bicep
def test_only_sage_may_call_the_model(template: dict[str, Any]) -> None:
    resources = _resources(_module(template, "foundry")["properties"]["template"])
    grants = [r for r in resources if r["type"].endswith("/roleAssignments")]

    assert len(grants) == 1
    assert "Microsoft.CognitiveServices/accounts" in json.dumps(grants[0]["scope"])
    assert grants[0]["properties"]["principalId"] == "[parameters('sagePrincipalId')]"
    assert grants[0]["properties"]["principalType"] == "ServicePrincipal"
    role = _module(template, "foundry")["properties"]["template"]["variables"]
    assert role["cognitiveServicesUserRoleId"] == _INVOKE_ROLE
    passed = _module(template, "foundry")["properties"]["parameters"]["sagePrincipalId"]
    assert "sageIdentityPrincipalId" in json.dumps(passed)


@needs_bicep
def test_every_consumer_receives_the_same_route(template: dict[str, Any]) -> None:
    names = ("abstractionProvider", "foundryResourceName", "abstractionMaxInputTokens")
    received = [
        {n: _module(template, module)["properties"]["parameters"][n] for n in names}
        for module in ("container-apps", "maintenance-job")
    ]

    assert received[0] == received[1]
    assert received[0]["abstractionProvider"] == {"value": "[parameters('abstractionProvider')]"}
    for name, output, otherwise in (
        ("foundryResourceName", "foundryResourceName", "''"),
        ("abstractionMaxInputTokens", "maxInputTokens", "0"),
    ):
        value = received[0][name]
        assert value.startswith("[if(variables('useFoundry'), createObject('value', reference(")
        assert f"'foundry'), '2025-04-01').outputs.{output}.value)" in value
        assert value.endswith(f", createObject('value', {otherwise}))]")


@needs_bicep
def test_the_input_ceiling_follows_the_capacity(template: dict[str, Any]) -> None:
    """Capacity is thousands of tokens a minute; a larger request is never admitted."""
    outputs = _module(template, "foundry")["properties"]["template"]["outputs"]

    assert outputs["maxInputTokens"]["value"] == (
        "[min(mul(parameters('capacity'), 1000), 100000)]"
    )


def test_the_config_names_foundry_coordinates_only_on_that_route() -> None:
    """The runtime refuses them beside another provider, so writing them
    unconditionally would stop the serving app from starting."""
    text = (INFRA / "modules" / "container-apps.bicep").read_text()

    block = re.search(r"var abstractionLines = concat\((.*?)\n\)\n", text, re.DOTALL)
    assert block, "container-apps.bicep must assemble the abstraction section once"
    always, conditional = block.group(1).split("abstractionProvider == 'foundry' ?")
    for key in ("foundry_resource:", "max_input_tokens:"):
        assert key not in always
        assert key in conditional.split("] : []")[0]
        assert text.count(key) == 1
    assert len(re.findall(r"^\], abstractionLines, \[$", text, re.MULTILINE)) == 2


def test_the_workflow_supplies_every_parameter_to_preview_and_apply() -> None:
    deploy = yaml.safe_load((REPO_ROOT / ".github/workflows/infra.yml").read_text())["jobs"][
        "deploy"
    ]
    runs = [
        step["run"].replace("\\\n", " ").split()
        for step in deploy["steps"]
        for verb in ("what-if", "create")
        if f"az deployment sub {verb}" in step.get("run", "")
    ]

    assert len(runs) == 2
    for parameter, variable in _PARAMS.items():
        source = "secrets" if variable == "FOUNDRY_ORGANIZATION_NAME" else "vars"
        assert f"{source}.{variable}" in deploy["env"][variable]
        for tokens in runs:
            assert f'{parameter}="${variable}"' in tokens
    # An unset variable arrives empty, which these parameters do not accept.
    for variable in set(_PARAMS.values()) - {"FOUNDRY_ORGANIZATION_NAME"}:
        assert "||" in deploy["env"][variable], variable


def test_the_workflow_refuses_the_route_without_an_organization() -> None:
    """Named before the preview, not by a nested module halfway through an apply."""
    deploy = yaml.safe_load((REPO_ROOT / ".github/workflows/infra.yml").read_text())["jobs"][
        "deploy"
    ]
    script = next(
        s["run"] for s in deploy["steps"] if "az deployment sub what-if" in s.get("run", "")
    )
    guard = script[script.index('if [ "$ABSTRACTION_PROVIDER"') :]
    guard = guard[: guard.index("\nfi\n") + 4]
    assert script.index(guard) < script.index("az deployment sub what-if")

    def run(provider: str, organization: str) -> int:
        env = {"ABSTRACTION_PROVIDER": provider, "FOUNDRY_ORGANIZATION_NAME": organization}
        return subprocess.run(["/bin/bash", "-euc", guard], env=env, timeout=30).returncode

    assert run("foundry", "") == 1
    assert run("foundry", "An Organization") == 0
    assert run("anthropic", "") == 0


def test_the_deploy_arms_the_preflight_with_sages_identity() -> None:
    """Without either value the Foundry check skips; the name is the module's."""
    deploy = yaml.safe_load((REPO_ROOT / ".github/workflows/infra.yml").read_text())["jobs"][
        "deploy"
    ]
    script = next(
        s["run"] for s in deploy["steps"] if "deploy/cloud-preflight.sh" in s.get("run", "")
    )
    tokens = script.replace("\\\n", " ").split()

    assert 'PREFLIGHT_FOUNDRY_PROBE_CMD="deploy/foundry-probe.sh"' in tokens
    assert 'PREFLIGHT_SAGE_IDENTITY="id-sage-$ENVIRONMENT_NAME"' in tokens
    assert "name: 'id-sage-${environmentName}'" in (INFRA / "modules/identity.bicep").read_text()

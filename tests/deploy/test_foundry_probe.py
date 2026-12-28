"""The Foundry deployment probe, run against a stand-in ``az``."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Final

SCRIPT: Final[Path] = Path(__file__).resolve().parents[2] / "deploy" / "foundry-probe.sh"
_SCOPE: Final[str] = "/subscriptions/s/resourceGroups/rg/providers/P/accounts/ai"


_PRINCIPAL: Final[str] = "sage-principal"

# Exactly what the probe asks for. The stand-in answers nothing else, so a
# changed query or filter fails here instead of receiving a hoped-for answer.
_READS: Final[dict[str, str]] = {
    "identity": "identity show --resource-group rg --name id-sage --query principalId --output tsv",
    "account": (
        "cognitiveservices account show --resource-group rg --name ai "
        "--query join('|', [id, to_string(properties.disableLocalAuth)]) --output tsv"
    ),
    "deployment": (
        "cognitiveservices account deployment show --resource-group rg --name ai "
        "--deployment-name claude-probe "
        "--query join('|', [properties.provisioningState, properties.model.name]) --output tsv"
    ),
    "grants": (
        f"role assignment list --scope {_SCOPE} --role Cognitive Services User "
        "--fill-principal-name false "
        f"--query length([?principalId=='{_PRINCIPAL}']) --output tsv"
    ),
}


def _probe(tmp_path: Path, **answers: list[str]) -> tuple[subprocess.CompletedProcess[str], int]:
    """Run the probe; return it with how often it read the grants.

    ``answers`` replaces one read's replies, given in order, the last repeating.
    """
    replies = {
        "identity": [_PRINCIPAL],
        "account": [f"{_SCOPE}|true"],
        "deployment": ["Succeeded|claude-probe"],
        "grants": ["1"],
        **answers,
    }
    (tmp_path / "script.json").write_text(
        json.dumps({_READS[name]: [name, reply] for name, reply in replies.items()})
    )
    az = tmp_path / "az"
    az.write_text(
        f"""#!{sys.executable}
import json, pathlib, sys
here = pathlib.Path(__file__).parent
name, replies = json.loads((here / "script.json").read_text())[" ".join(sys.argv[1:])]
count = here / (name + ".count")
seen = int(count.read_text()) if count.exists() else 0
count.write_text(str(seen + 1))
reply = replies[min(seen, len(replies) - 1)]
sys.exit(3) if reply == "ERROR" else print(reply)
"""
    )
    az.chmod(0o755)
    for stale in tmp_path.glob("*.count"):
        stale.unlink()
    proc = subprocess.run(
        ["bash", str(SCRIPT), "rg", "ai", "claude-probe", "id-sage"],
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            "FOUNDRY_PROBE_ATTEMPTS": "3",
            "FOUNDRY_PROBE_DELAY": "0",
        },
        timeout=30,
    )
    count = tmp_path / "grants.count"
    return proc, int(count.read_text()) if count.exists() else 0


def test_reports_the_deployment_sign_in_and_sages_grant(tmp_path: Path) -> None:
    proc, _ = _probe(tmp_path)

    assert proc.returncode == 0, proc.stderr
    assert proc.stdout == "Succeeded|claude-probe|disabled|1\n"


def test_key_sign_in_is_disabled_only_when_azure_says_so(tmp_path: Path) -> None:
    for reading in ("false", "null", ""):
        proc, _ = _probe(tmp_path, account=[f"{_SCOPE}|{reading}"])
        assert proc.stdout.split("|")[2] == "enabled", reading


def test_a_grant_missing_from_one_listing_is_read_again(tmp_path: Path) -> None:
    proc, reads = _probe(tmp_path, grants=["0", "1"])
    assert proc.stdout.endswith("|1\n")
    assert reads == 2

    proc, reads = _probe(tmp_path, grants=["0"])
    assert proc.stdout.endswith("|0\n")
    assert reads == 3


def test_an_unreadable_answer_prints_no_reading(tmp_path: Path) -> None:
    for name in _READS:
        proc, _ = _probe(tmp_path, **{name: ["ERROR"]})
        assert proc.returncode != 0, name
        assert proc.stdout == "", name
    for name in ("identity", "account", "deployment"):
        proc, _ = _probe(tmp_path, **{name: [""]})
        assert proc.returncode == 1, name
        assert proc.stdout == "", name


def test_usage_is_refused_without_every_argument() -> None:
    proc = subprocess.run(["bash", str(SCRIPT), "rg", "ai", "m"], capture_output=True, timeout=30)

    assert proc.returncode == 2

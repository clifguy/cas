"""The Orchestration API names the MCP transport CAS actually serves.

CAS serves MCP over the Streamable HTTP transport only (CAS-ADR-034), and its
deployments are organized by profile rather than by phase (CAS-ADR-042). The
event-stream operation's description therefore names Streamable HTTP for MCP
clients and promises no transport by phase.
"""

from __future__ import annotations

import re
from pathlib import Path

from tests.helpers.spec_loading import load_yaml

_SPEC = (
    Path(__file__).resolve().parents[2]
    / "docs"
    / "fs"
    / "root_harness"
    / "orchestration_api.openapi.yaml"
)


def _event_stream_description() -> str:
    spec = load_yaml(_SPEC)
    return spec["paths"]["/workflows/{execution_id}/events"]["get"]["description"]


def test_event_stream_names_the_streamable_http_transport() -> None:
    description = _event_stream_description()
    assert "Streamable HTTP" in description
    assert "stdio" not in description.lower()


def test_orchestration_api_carries_no_phase_language() -> None:
    """No part of the specification, comments included, schedules anything by
    numbered phase."""
    assert "phase" not in _event_stream_description().lower()
    text = _SPEC.read_text(encoding="utf-8")
    assert not re.search(r"\bphase\s*\d", text, re.IGNORECASE)

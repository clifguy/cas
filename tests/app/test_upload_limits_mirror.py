"""The web client restates two of the server's upload limits; hold them equal."""

import re
from pathlib import Path

from app.backend import transport
from sage.services import transfer

_CLIENT = Path(__file__).resolve().parents[2] / "app" / "src" / "api" / "ingest.ts"


def test_the_web_client_restates_the_servers_default_ceiling():
    declared = re.findall(
        r"^export const MAX_BATCH_UPLOAD_BYTES = (\d+);$", _CLIENT.read_text(), re.M
    )
    assert declared == [str(transfer.DEFAULT_MAX_BATCH_UPLOAD_BYTES)]


def test_the_web_client_restates_how_long_a_browser_may_be_silent():
    declared = re.findall(r"paused for (\d+) seconds", _CLIENT.read_text())
    assert declared == [f"{transport.BODY_SILENCE_SECONDS:g}"]

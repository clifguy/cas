"""The batch upload says to check its size first, since its refusal can come late."""

import re
from pathlib import Path

import pytest
import yaml

from sage.api.routers.ingestion import router
from sage.services import transfer

SPEC = Path(__file__).resolve().parents[2] / "docs/fs/sage/sage_core_api.openapi.yaml"
PATH = "/sage_vaults/{vault_id}/documents:batch"

LATE = (
    "A gateway in front of SAGE may deliver this refusal only after the whole "
    "body is sent, or answer with a timeout of its own instead."
)


def _flat(text):
    return re.sub(r"\s+", " ", text)


def _published():
    return yaml.safe_load(SPEC.read_text())["paths"][PATH]["post"]


def _route():
    [route] = [r for r in router.routes if r.path.endswith("/documents:batch")]
    return route


def _size_paragraph():
    [paragraph] = [
        _flat(p)
        for p in re.split(r"\n\s*\n|\n", _published()["description"])
        if p.startswith("Check the total size")
    ]
    return paragraph


def test_the_operation_says_to_check_the_size_before_sending():
    paragraph = _size_paragraph()
    assert "before sending" in paragraph
    assert "`batch_upload_too_large`" in paragraph


def test_the_operation_says_the_refusal_may_be_late_or_a_timeout():
    paragraph = _size_paragraph()
    assert "only after the whole body is sent" in paragraph
    assert "a timeout of its own (408)" in paragraph
    assert "Do not send the same upload again" in paragraph


def test_the_operation_names_the_default_limit():
    limit = transfer.DEFAULT_MAX_BATCH_UPLOAD_BYTES
    stated = re.findall(r"(\d+) MiB \((\d+) bytes\)", _size_paragraph())
    assert stated == [(str(limit // (1024 * 1024)), str(limit))]


@pytest.mark.parametrize("surface", ["specification", "route"])
def test_the_refusal_says_it_may_arrive_late(surface):
    description = {
        "specification": lambda: _published()["responses"]["413"]["description"],
        "route": lambda: _route().responses[413]["description"],
    }[surface]()
    assert description.startswith("`batch_upload_too_large`:")
    assert LATE in _flat(description)

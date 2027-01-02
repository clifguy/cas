"""A renamed field in a specification fails the client's build.

The types are regenerated from a changed copy of the specifications into a copy of the
client, and the client's own build command runs there. It needs the client's installed
packages, so the full suite skips it; CI runs it in the job that has them, where
``SAGE_TEST_APP_BUILD=1`` turns a missing installation into a failure.

A change to a specification can need an edit in any of these places:

- ``TYPES``, ``EVENTS``, ``QUERIES`` and ``ERROR_CODES`` in the generator, when a
  component, path or stream is renamed, moved or removed. It stops and names the entry.
- ``OMITTED_ARMS``, ``OMITTED_PROPERTIES``, ``WIDENED`` and ``OWN_PROPERTIES_ONLY`` in the
  generator, when an exception no longer applies. It stops and names that one too.
- ``_NOT_WRITTEN`` in the generator, when a schema uses a new keyword that leaves its shape
  alone: one that limits values, or only describes, such as ``deprecated``, ``readOnly`` or
  ``$comment``. One that changes the shape needs a rendering instead. It stops and names
  either.
- ``app/src/api/appTypes.ts`` and ``CLIENT_TYPES`` in ``test_app_types.py``, when an open
  object the client reads by hand gains a published shape. Nothing stops for this one.
- ``INGEST_EVENTS`` in ``app/src/api/ingest.ts`` and ``REABSTRACT_EVENTS`` in
  ``app/src/api/maintenance.ts``, when a stream gains, loses or renames an event. The view
  that reads the stream handles the event too.
- The cases below, when a name they use changes. Each stands for one way the client meets
  a name, so when its route is removed, move the case to another name met in that way
  rather than deleting it.
"""

from __future__ import annotations

import copy
import os
import re
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any, Final

import pytest

from scripts import generate_app_types as generator

APP: Final[Path] = generator.REPO_ROOT / "app"
MODULES: Final[Path] = APP / "node_modules"
REQUIRED: Final[bool] = os.environ.get("SAGE_TEST_APP_BUILD") == "1"

pytestmark = pytest.mark.skipif(
    not REQUIRED and not (MODULES / ".bin" / "tsc").exists(),
    reason="the client's packages are not installed: run npm ci in app/",
)

_COMPONENTS: Final[str] = "/components/schemas/"
_UPLOAD_FORM: Final[str] = generator.TYPES["BatchIngestUploadForm"][1]


def _renamed(source: str, pointer: str, field: str) -> dict[str, Any]:
    """The specifications with one field renamed, in the schema and its alternatives."""
    specs = copy.deepcopy(generator.load_specs())

    def at(path: str) -> dict[str, Any]:
        node = specs[source]
        for part in path.split("/")[1:]:
            node = node[part.replace("~1", "/")]
        return node

    new = f"{field}_renamed"
    schema = at(pointer)
    assert field in schema["properties"]
    for part in (schema, *(at(arm["$ref"][1:]) for arm in schema.get("oneOf", []))):
        part["properties"] = {
            new if key == field else key: value for key, value in part["properties"].items()
        }
        part["required"] = [new if key == field else key for key in part.get("required", [])]
    return specs


def _build(root: Path, types: str) -> subprocess.CompletedProcess[str]:
    """Run the client's build on a copy that differs only in its generated types."""
    for name in ("src", "public"):
        shutil.copytree(APP / name, root / name)
    for path in (*APP.glob("tsconfig*.json"), APP / "package.json", APP / "index.html",
                 APP / "vite.config.ts"):  # fmt: skip
        shutil.copy(path, root / path.name)
    # A directory of links, so build caches are written in the copy.
    (root / "node_modules").mkdir()
    for entry in MODULES.iterdir():
        if entry.name not in (".tmp", ".vite"):
            (root / "node_modules" / entry.name).symlink_to(entry)
    (root / "src" / "api" / "types.ts").write_text(types, encoding="utf-8")
    return subprocess.run(
        ["npm", "run", "build"], cwd=root, capture_output=True, text=True, timeout=300
    )


def test_the_copied_client_builds_unchanged(tmp_path: Path) -> None:
    result = _build(tmp_path, generator.render())
    assert result.returncode == 0, result.stdout + result.stderr


# One published field for each way the client meets one.
@pytest.mark.parametrize(
    ("source", "pointer", "field"),
    [
        pytest.param(
            generator.CORE, _COMPONENTS + "VaultStatsResponse", "total_documents", id="response"
        ),
        pytest.param(generator.CORE, _COMPONENTS + "DiscoverRequest", "sort_order", id="request"),
        pytest.param(generator.CORE, _COMPONENTS + "SummaryEvent", "error_count", id="stream"),
        pytest.param(
            generator.APP, _COMPONENTS + "ScanResultResponse", "sage_status", id="app-response"
        ),
        pytest.param(generator.APP, _COMPONENTS + "IngestFileItem", "file_path", id="app-request"),
        pytest.param(generator.CORE, _COMPONENTS + "EdgeDefinition", "writable", id="edge-type"),
        pytest.param(generator.CORE, _COMPONENTS + "EdgeVocabulary", "entries", id="edge-types"),
        pytest.param(generator.CORE, _COMPONENTS + "ErrorResponse", "code", id="error"),
        pytest.param(generator.APP, _COMPONENTS + "ErrorResponse", "message", id="app-error"),
        pytest.param(
            generator.CORE,
            _COMPONENTS + "BatchUploadTooLargeErrorDetail",
            "max_bytes",
            id="upload-limit",
        ),
        pytest.param(
            generator.CORE,
            _COMPONENTS + "InvalidParameterErrorDetail",
            "constraint",
            id="invalid-parameter",
        ),
        pytest.param(generator.CORE, _UPLOAD_FORM, "files", id="form-files"),
        pytest.param(generator.CORE, _UPLOAD_FORM, "metadata", id="form-metadata"),
        pytest.param(generator.CONFIG, "/properties/vault", "brain_root", id="vault-config"),
    ],
)
def test_a_renamed_field_fails_the_build(
    tmp_path: Path, source: str, pointer: str, field: str
) -> None:
    result = _build(tmp_path, generator.render(_renamed(source, pointer, field)))
    assert result.returncode != 0
    errors = re.findall(r"^(src/\S+?)\(\d+,\d+\): error TS\d+: (.*)$", result.stdout, re.M)
    client = [message for path, message in errors if "test" not in path]
    assert any(field in message for message in client), result.stdout + result.stderr


def _query_parameter(specs: dict[str, Any], path: str, name: str) -> None:
    parameters = specs[generator.CORE]["paths"][path]["get"]["parameters"]
    next(each for each in parameters if each.get("name") == name)["name"] = "renamed"


def _event_type(specs: dict[str, Any]) -> None:
    schemas = specs[generator.CORE]["components"]["schemas"]
    schemas["ReabstractSummaryEvent"]["properties"]["event_type"] = {"const": "renamed"}


def _added_event(specs: dict[str, Any]) -> None:
    """The upload stream gains an event the client has never heard of."""
    schemas = specs[generator.CORE]["components"]["schemas"]
    schemas["NoticeEvent"] = {
        "type": "object",
        "required": ["event_type"],
        "properties": {"event_type": {"const": "notice"}},
    }
    path = specs[generator.CORE]["paths"]["/sage_vaults/{vault_id}/documents:batch"]
    path["post"]["responses"]["200"]["description"] += " components.schemas.NoticeEvent"


def _error_code(specs: dict[str, Any]) -> None:
    for name in (generator.CORE, generator.APP):
        mapping = specs[name]["components"]["schemas"]["ErrorResponse"]["discriminator"]["mapping"]
        mapping["renamed"] = mapping.pop("auth_required")


def _status(specs: dict[str, Any]) -> None:
    values = specs[generator.CORE]["components"]["schemas"]["PipelineStatus"]["enum"]
    values[values.index("abstraction_skipped")] = "renamed"


def _listed_value(
    source: str, component: str, field: str, value: str, new: list[str]
) -> Callable[[dict[str, Any]], None]:
    """A change that puts ``new`` in place of one of a property's listed values."""

    def change(specs: dict[str, Any]) -> None:
        values = specs[source]["components"]["schemas"][component]["properties"][field]["enum"]
        at = values.index(value)
        values[at : at + 1] = new

    return change


_SCAN_STATUS: Final = (generator.APP, "ScanResultResponse", "sage_status", "modified")
_FIELD_SOURCE: Final = (generator.CORE, "ExtractedField", "source", "content")
_PENDING: Final[str] = "/sage_vaults/{vault_id}/pending-metadata"
_DEFAULT: Final[str] = "/sage_vaults/default-config"


@pytest.mark.parametrize(
    ("change", "file", "word"),
    [
        pytest.param(
            lambda specs: _query_parameter(specs, _PENDING, "offset"),
            "src/api/review.ts",
            "'offset'",
            id="query-parameter",
        ),
        pytest.param(
            lambda specs: _query_parameter(specs, _DEFAULT, "vault_id"),
            "src/api/vaults.ts",
            "'vault_id'",
            id="required-query-parameter",
        ),
        pytest.param(_event_type, "src/api/maintenance.ts", "'summary'", id="event-type"),
        pytest.param(_added_event, "src/api/ingest.ts", "'notice'", id="added-event-type"),
        pytest.param(_error_code, "src/api/client.ts", '"auth_required"', id="error-code"),
        pytest.param(_status, "src/api/maintenance.ts", '"abstraction_skipped"', id="status"),
        pytest.param(
            _listed_value(*_SCAN_STATUS, ["renamed"]),
            "src/views/Ingest.tsx",
            "'modified'",
            id="scan-status",
        ),
        pytest.param(
            _listed_value(*_FIELD_SOURCE, ["renamed"]),
            "src/views/Review.tsx",
            "'content'",
            id="field-source",
        ),
    ],
)
def test_a_renamed_parameter_or_value_fails_the_build(
    tmp_path: Path, change: Callable[[dict[str, Any]], None], file: str, word: str
) -> None:
    """Names the client writes as strings, which only a comparison or a check exposes."""
    specs = copy.deepcopy(generator.load_specs())
    change(specs)
    result = _build(tmp_path, generator.render(specs))
    assert result.returncode != 0
    errors = re.findall(rf"^{re.escape(file)}\(.*$(?:\n  .*)*", result.stdout, re.M)
    assert any(word in error for error in errors), result.stdout + result.stderr


def test_an_added_value_with_a_fallback_builds(tmp_path: Path) -> None:
    """The client shows a scan status or field source it does not know in gray."""
    specs = copy.deepcopy(generator.load_specs())
    for place in (_SCAN_STATUS, _FIELD_SOURCE):
        _listed_value(*place, [place[-1], "added"])(specs)
    types = generator.render(specs)
    assert types.count("'added'") == 2
    result = _build(tmp_path, types)
    assert result.returncode == 0, result.stdout + result.stderr

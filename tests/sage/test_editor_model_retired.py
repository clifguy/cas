"""The vault configuration carries no editor model (CAS-ADR-044, CAS-ADR-056).

Admission to SAGE is a single group gate and write identity is the
request-derived principal, client and asserted agent. The vault member roles
(``vault.members``) and the per-document editor default
(``access_control_defaults``) described a registry-backed write-control model
that nothing enforced; they are retired from the schema, the model, the
contracts and the ROOT Harness agent-registration surface.

Stored configuration validation ignores a retired key. The YAML fixture
helper also logs a warning for the key. A request carrying the key is refused.

Anti-coincidental-pass discipline:

* Each absence check carries a positive control on a field that must still be
  present, so a check reading the wrong model, schema path or document passes
  nothing.
* The YAML tests confirm that the fixture carries the retired key before
  validating it.
* The refusal tests validate the same dict without the key as a control, and
  require the error to name the key, so a refusal for any other reason fails.
"""

from __future__ import annotations

import copy
import json
import logging
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from sage.api.errors import VaultConfigValidationError
from sage.app import create_app
from sage.config import SageCoreConfig, VaultConfig, VaultIdentity
from sage.models.schemas import UpdateVaultConfigRequest
from sage.vault_management import _validate_config
from tests.helpers.vault_config_file import load_vault_config

_REPO_ROOT = Path(__file__).resolve().parents[2]
_FS = _REPO_ROOT / "docs" / "fs"
_VAULT_CONFIG_SCHEMA = _FS / "sage" / "vault_config.schema.json"
_CORE_SPEC = _FS / "sage" / "sage_core_api.openapi.yaml"
_MCP_CATALOG = _FS / "sage" / "sage_mcp_tools.catalog.json"
_ORCHESTRATION_SPEC = _FS / "root_harness" / "orchestration_api.openapi.yaml"
_AGENT_SCHEMA = _FS / "root_harness" / "agent.schema.json"

_ACCESS_DEFAULTS = {"new_documents_restricted": False}
_MEMBERS = [{"user_id": "user1", "role": "editor"}]


def _with_retired(config: dict, key: str) -> dict:
    """Return a copy of ``config`` carrying the retired ``key`` (dotted path)."""
    stale = copy.deepcopy(config)
    if key == "access_control_defaults":
        stale["access_control_defaults"] = dict(_ACCESS_DEFAULTS)
    elif key == "vault.members":
        stale["vault"]["members"] = copy.deepcopy(_MEMBERS)
    elif key == "source_adapters":
        stale["source_adapters"] = {"adapters": [{"source_type": "markdown", "enabled": False}]}
    else:
        raise AssertionError(key)
    return stale


def _carries(config: dict, key: str) -> bool:
    head, _, tail = key.partition(".")
    if not tail:
        return head in config
    return tail in config.get(head, {})


_EDITOR_MODEL_KEYS = ("access_control_defaults", "vault.members")


# ---------------------------------------------------------------------------
# Model and schema
# ---------------------------------------------------------------------------


def test_vault_config_declares_no_member_roles_or_access_defaults() -> None:
    assert "access_control_defaults" not in VaultConfig.model_fields
    assert "members" not in VaultIdentity.model_fields
    # Positive controls: the lookups read the real models.
    assert "adapter_defaults" in VaultConfig.model_fields
    assert "timezone" in VaultIdentity.model_fields


def test_schema_declares_no_member_roles_or_access_defaults() -> None:
    schema = json.loads(_VAULT_CONFIG_SCHEMA.read_text())
    vault_properties = schema["properties"]["vault"]["properties"]
    assert "access_control_defaults" not in schema["properties"]
    assert "members" not in vault_properties
    # Positive control: the path addresses the vault identity block.
    assert "timezone" in vault_properties


# ---------------------------------------------------------------------------
# A stored configuration still carrying a retired key
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "keys",
    [("access_control_defaults",), ("vault.members",), _EDITOR_MODEL_KEYS],
    ids=["access_control_defaults", "vault.members", "both"],
)
def test_stored_config_with_retired_keys_loads(
    minimal_vault_config_dict: dict, tmp_path: Path, keys: tuple[str, ...]
) -> None:
    """The YAML helper validates under the stored context and drops retired keys."""
    stale = minimal_vault_config_dict
    for key in keys:
        stale = _with_retired(stale, key)
    path = tmp_path / "vault_config.yaml"
    path.write_text(yaml.dump(stale, sort_keys=False))
    on_disk = yaml.safe_load(path.read_text())
    assert all(_carries(on_disk, key) for key in keys)

    config = load_vault_config(path)

    assert config.vault.id == minimal_vault_config_dict["vault"]["id"]
    dumped = config.model_dump()
    assert not any(_carries(dumped, key) for key in _EDITOR_MODEL_KEYS)


def test_stored_retired_keys_log_one_warning_each(
    minimal_vault_config_dict: dict, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Loading a stale YAML fixture logs one warning per retired key."""
    clean = tmp_path / "clean.yaml"
    clean.write_text(yaml.dump(minimal_vault_config_dict, sort_keys=False))
    with caplog.at_level(logging.WARNING, logger="sage.config"):
        load_vault_config(clean)
    assert [r for r in caplog.records if "is retired and ignored" in r.getMessage()] == []

    stale = minimal_vault_config_dict
    for key in _EDITOR_MODEL_KEYS:
        stale = _with_retired(stale, key)
    path = tmp_path / "stale.yaml"
    path.write_text(yaml.dump(stale, sort_keys=False))

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="sage.config"):
        load_vault_config(path)

    messages = [
        r.getMessage() for r in caplog.records if "is retired and ignored" in r.getMessage()
    ]
    vault_id = minimal_vault_config_dict["vault"]["id"]
    for key in _EDITOR_MODEL_KEYS:
        naming = [m for m in messages if f"'{key}'" in m]
        assert len(naming) == 1, (key, messages)
        assert vault_id in naming[0]


# ---------------------------------------------------------------------------
# A request carrying a retired key
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("key", [*_EDITOR_MODEL_KEYS, "source_adapters"])
def test_request_carrying_retired_key_is_refused(minimal_vault_config_dict: dict, key: str) -> None:
    # Control: the same configuration without the key is a valid request.
    _validate_config(copy.deepcopy(minimal_vault_config_dict))

    with pytest.raises(VaultConfigValidationError) as excinfo:
        _validate_config(_with_retired(minimal_vault_config_dict, key))

    # The refusal is one message, naming the section first: a model-level
    # error carries no location to prefix, and no framework preamble.
    (message,) = excinfo.value.detail["errors"]
    assert message.startswith(f"'{key}' is retired: "), message


def test_update_request_rejects_access_control_defaults() -> None:
    with pytest.raises(ValidationError):
        UpdateVaultConfigRequest.model_validate({"access_control_defaults": {}})
    # Control: a declared section is accepted.
    UpdateVaultConfigRequest.model_validate({"adapter_defaults": {}})


# ---------------------------------------------------------------------------
# Published contracts
# ---------------------------------------------------------------------------


def _contract_text(which: str) -> str:
    if which == "served":
        return json.dumps(create_app(stack_config=SageCoreConfig()).openapi())
    if which == "published":
        return _CORE_SPEC.read_text()
    return _MCP_CATALOG.read_text()


@pytest.mark.parametrize("which", ["served", "published", "catalog"])
def test_contracts_declare_no_editor_model(which: str) -> None:
    text = _contract_text(which)
    # Positive control: the document describes the vault-config surface.
    assert "adapter_defaults" in text
    assert "access_control_defaults" not in text
    assert "new_documents_restricted" not in text


@pytest.mark.parametrize("path", [_ORCHESTRATION_SPEC, _AGENT_SCHEMA], ids=lambda p: p.name)
def test_root_harness_specs_describe_no_sage_user(path: Path) -> None:
    text = path.read_text()
    # Positive control: the file is the agent-registration surface.
    assert "agent_id" in text
    lowered = text.lower()
    assert "sage user" not in lowered
    assert "dual_write_failure" not in lowered
    assert "editor-based" not in lowered


def test_register_agent_declares_no_dual_write_response() -> None:
    spec = yaml.safe_load(_ORCHESTRATION_SPEC.read_text())
    operation = spec["paths"]["/agents"]["post"]
    assert operation["operationId"] == "register_agent"
    responses = operation["responses"]
    assert {"201", "400", "409"} <= set(responses)
    assert "500" not in responses


async def test_backfill_script_loads_a_stored_config_with_retired_keys(
    minimal_vault_config_dict: dict, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A repository script reading a stored config tolerates it as the server does."""
    from scripts import backfill_references_mentions as script

    stale = minimal_vault_config_dict
    for key in _EDITOR_MODEL_KEYS:
        stale = _with_retired(stale, key)
    vault_id = stale["vault"]["id"]
    from psycopg import sql
    from psycopg.types.json import Jsonb

    from sage.mcp_init import get_stack_config, resolve_stack_storage_provisioner

    provisioner = resolve_stack_storage_provisioner(get_stack_config())
    await provisioner._bootstrap(vault_id)
    async with provisioner._plain_connection() as conn:
        await conn.execute(
            sql.SQL("INSERT INTO {} (config) VALUES (%s)").format(
                sql.Identifier(vault_id, "vault_config"),
            ),
            (Jsonb(stale),),
        )

    config = await script._load_vault_config(vault_id)

    assert config.vault.id == stale["vault"]["id"]


def _with_null_placeholders(config: dict) -> dict:
    """``config`` as a model still declaring the retired fields wrote it back."""
    written = copy.deepcopy(config)
    written["access_control_defaults"] = None
    written["vault"]["members"] = None
    return written


def test_null_placeholders_are_not_retired_sections(
    minimal_vault_config_dict: dict, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The YAML helper skips warnings for null retired fields and requests accept them.

    Older configuration dumps recorded unset fields as explicit nulls. A
    non-null value still warns in the fixture loader and is refused on requests.
    """
    from sage.config import without_null_retired_sections

    written = _with_null_placeholders(minimal_vault_config_dict)
    path = tmp_path / "vault_config.yaml"
    path.write_text(yaml.dump(written, sort_keys=False))
    on_disk = yaml.safe_load(path.read_text())
    assert all(_carries(on_disk, key) for key in _EDITOR_MODEL_KEYS)

    with caplog.at_level(logging.WARNING, logger="sage.config"):
        config = load_vault_config(path)
    assert [r for r in caplog.records if "is retired and ignored" in r.getMessage()] == []
    assert not any(_carries(config.model_dump(), key) for key in _EDITOR_MODEL_KEYS)

    _validate_config(without_null_retired_sections(written))

    valued = copy.deepcopy(written)
    valued["vault"]["members"] = copy.deepcopy(_MEMBERS)
    valued_path = tmp_path / "valued.yaml"
    valued_path.write_text(yaml.dump(valued, sort_keys=False))
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="sage.config"):
        load_vault_config(valued_path)
    assert [
        r for r in caplog.records if "'vault.members' is retired and ignored" in r.getMessage()
    ] != []
    with pytest.raises(VaultConfigValidationError) as exc:
        _validate_config(without_null_retired_sections(valued))
    [message] = exc.value.detail["errors"]
    assert message.startswith("'vault.members' is retired: ")


@pytest.mark.parametrize(
    "paths",
    [
        (key,)
        for key in (
            "bogus_section",
            "vault.timezon",
            "vault.zz",
            "document_types.zz",
            "document_types.doc_types.0.zz",
            "lifecycle.zz",
            "lifecycle.states.0.zz",
            "lifecycle.transitions.0.zz",
            "abstraction.zz",
            "timing.zz",
            "retrieval_health.zz",
        )
    ]
    + [("vault.timezon", "bogus_section")],
)
def test_request_validation_refuses_an_unknown_key_at_every_model_level(
    minimal_vault_config_dict, paths
):
    config = minimal_vault_config_dict
    for section in ("metadata_extraction", "edge_inference"):
        config[section]["custom"] = 1
    _validate_config(config)
    for path in paths:
        target = config
        *parts, key = path.split(".")
        for part in parts:
            target = target[int(part)] if part.isdigit() else target.setdefault(part, {})
        target[key] = None if path == "vault.zz" else 1
    with pytest.raises(VaultConfigValidationError) as exc:
        _validate_config(config)
    assert exc.value.detail["errors"] == [
        f"{path}: Extra inputs are not permitted" for path in paths
    ]


def test_stored_and_legacy_reads_ignore_unknown_keys(tmp_path, minimal_vault_config_dict):
    from sage.config import STORED_CONFIG_CONTEXT

    config = minimal_vault_config_dict
    config["bogus_section"] = {}
    config["vault"]["legacy_field"] = 1
    config["abstraction"]["provider"] = "old"
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(config))
    for model in (
        VaultConfig.model_validate(config, context=STORED_CONFIG_CONTEXT),
        load_vault_config(path),
    ):
        data = model.model_dump()
        assert "bogus_section" not in data
        assert "legacy_field" not in data["vault"]
        assert "provider" not in data["abstraction"]


def test_a_retired_section_is_named_retired_not_unknown(minimal_vault_config_dict):
    with pytest.raises(VaultConfigValidationError) as exc:
        _validate_config(_with_retired(minimal_vault_config_dict, "source_adapters"))
    [message] = exc.value.detail["errors"]
    assert "'source_adapters' is retired" in message and "Extra inputs" not in message

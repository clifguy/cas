"""Load YAML test fixtures using the stored configuration validation context."""

import logging
from pathlib import Path

import yaml

from sage.config import _RETIRED_SECTIONS, STORED_CONFIG_CONTEXT, VaultConfig, retired_sections_in

logger = logging.getLogger("sage.config")


def warn_on_retired_sections(raw: object) -> None:
    """Log one WARNING per retired section a raw vault config still carries.

    Operates on the raw mapping rather than the parsed model because
    ``VaultConfig`` ignores unknown keys, so by the time a model exists the
    stale section is already gone. Silent on a config that carries none.
    """
    if not isinstance(raw, dict):
        return
    vault_id = (
        raw.get("vault", {}).get("id", "<unknown>")
        if isinstance(raw.get("vault"), dict)
        else "<unknown>"
    )
    for section in retired_sections_in(raw):
        logger.warning(
            "vault '%s': config section '%s' is retired and ignored; %s",
            vault_id,
            section,
            _RETIRED_SECTIONS[section],
        )


def load_vault_config(config_path: Path) -> VaultConfig:
    """Load and validate vault config from a YAML file.

    The tier3 validator cache is built by ``VaultConfig.model_post_init``
    during ``model_validate``; a malformed ``metadata_schema`` therefore
    surfaces as ``jsonschema.SchemaError`` propagating from
    ``model_validate``. Callers in upper layers (e.g.
    ``sage.vault_management._validate_config``) wrap the error as
    ``VaultConfigValidationError`` for the SAGE API error surface.
    """
    with open(config_path) as f:
        raw = yaml.safe_load(f)
    warn_on_retired_sections(raw)
    # An on-disk configuration is a fact, not a request: see
    # STORED_CONFIG_CONTEXT. Direct validation on the create/update paths
    # stays strict.
    return VaultConfig.model_validate(raw, context=STORED_CONFIG_CONTEXT)

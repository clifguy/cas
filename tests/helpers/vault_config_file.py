"""Load YAML test fixtures using the stored configuration validation context."""

import logging
from pathlib import Path

import yaml

from sage.config import _RETIRED_SECTIONS, STORED_CONFIG_CONTEXT, VaultConfig, retired_sections_in

logger = logging.getLogger("sage.config")


def warn_on_retired_sections(raw: object) -> None:
    """Log one warning per retired section in a raw YAML fixture.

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
    """Validate a YAML fixture with the stored configuration context.

    ``VaultConfig.model_post_init`` builds its tier3 validator cache during
    model validation. A malformed ``metadata_schema`` propagates as
    ``jsonschema.SchemaError``.
    """
    with open(config_path) as f:
        raw = yaml.safe_load(f)
    warn_on_retired_sections(raw)
    # Apply the same validation context as a PostgreSQL configuration read.
    return VaultConfig.model_validate(raw, context=STORED_CONFIG_CONTEXT)

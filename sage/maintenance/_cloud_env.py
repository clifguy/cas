"""Shared environment plumbing for the in-VNet cloud maintenance entrypoints.

The cloud maintenance jobs run as lifespan-less ``python -m`` processes, so
nothing populates the stack-config singleton; each entrypoint builds its cloud
configuration straight from the environment the job image carries. This module
holds that builder and the truthy-flag parser so every entrypoint reads the
same coordinates the same way.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from sage.config import SageCoreConfig


def truthy(value: str | None, *, default: bool) -> bool:
    """Parse a flag-style environment value; empty/missing yields ``default``."""
    if not value:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def config_from_env(env: Mapping[str, str]) -> SageCoreConfig:
    """Build the cloud stack config from the baked job environment.

    A lifespan-less ``python -m`` job never populates the stack-config singleton, so
    the coordinates are read straight from the environment the job carries (the same
    self-contained pattern the sibling ``cloud_bootstrap`` job uses): the private
    Postgres FQDN/database and the SAGE role to connect as, and the SharePoint
    site/drive/root the document-store binding addresses. The maintenance jobs are
    cloud-only, so the profile and vault-source backend are fixed here. A missing
    required coordinate fails loud.

    The abstraction block is optional: only a job that regenerates semantic
    abstracts resolves that seam, and it validates the model itself before doing
    any work. The purge and teardown entrypoints never touch it, so an
    environment that declares no model still yields a usable config.
    """
    from sage.config import (
        SageCoreConfig,
        StackAbstractionConfig,
        StackDocumentStoreConfig,
        StackPostgresConfig,
    )

    def _required(key: str) -> str:
        value = env.get(key)
        if not value:
            raise ValueError(f"missing required environment variable {key!r}")
        return value

    limit = env.get("ABSTRACTION_MAX_INPUT_TOKENS")
    return SageCoreConfig(
        profile="cloud",
        vault_source_backend="document_store",
        postgres=StackPostgresConfig(
            host=_required("PG_FQDN"),
            database=_required("PG_DATABASE"),
            user=_required("PG_USER"),
            sslmode="require",
        ),
        abstraction=StackAbstractionConfig(
            provider=env.get("ABSTRACTION_PROVIDER") or "anthropic",
            model=env.get("ABSTRACTION_MODEL") or None,
            foundry_resource=env.get("ABSTRACTION_FOUNDRY_RESOURCE") or None,
            max_input_tokens=int(limit) if limit else None,
        ),
        document_store=StackDocumentStoreConfig(
            site_id=_required("SHAREPOINT_SITE_ID"),
            drive_id=_required("SHAREPOINT_DRIVE_ID"),
            root_path=env.get("SHAREPOINT_ROOT_PATH") or "vaults",
        ),
    )

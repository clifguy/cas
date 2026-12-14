"""Import one legacy declaration into its existing vault schema (CAS-ADR-063)."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path

import yaml
from psycopg import Rollback, sql
from psycopg.types.json import Jsonb

from sage.build_info import BUILD_IDENTITY
from sage.config import (
    STORED_CONFIG_CONTEXT,
    VaultConfig,
    load_vault_config,
    warn_on_retired_sections,
)
from sage.storage.postgres.schema import refuse_reserved_schema, vault_config_table_ddl
from sage.storage_binding import PostgresVaultStorageProvisioner, stored_config_document


@dataclass
class ConversionReport:
    """One attempt's config import and read-back evidence."""

    vault: str
    database: str
    mode: str
    build: str = BUILD_IDENTITY
    config_source: str | None = None
    legacy_sha256: str | None = None
    fingerprint_before: str | None = None
    fingerprint_after: str | None = None
    config_action: str | None = None
    error: str | None = None

    def print(self) -> None:
        print(json.dumps(asdict(self), indent=2))


async def convert_vault(
    provisioner: PostgresVaultStorageProvisioner,
    vault_id: str,
    read_legacy: Callable[[], bytes | None],
    *,
    source: str,
    apply: bool,
    report: ConversionReport | None = None,
    local_path: Path | None = None,
) -> ConversionReport:
    """Import a config or preview the import, without opening a vault's trees."""
    refuse_reserved_schema(vault_id)
    if report is None:
        report = ConversionReport(
            vault_id,
            provisioner.postgres_config.database,
            "apply" if apply else "dry-run",
        )
    schemas = await provisioner.list_vault_schemas()
    if vault_id not in schemas:
        raise ValueError(f"vault {vault_id!r} has no existing documents schema")
    row = await provisioner.read_vault_config(vault_id)
    if row is not None:
        report.config_action = "already stored"
        report.fingerprint_after = _stored_config(row[0]).fingerprint()
        return report

    report.config_source = source
    legacy = read_legacy()
    if legacy is None:
        raise ValueError(f"legacy configuration for vault {vault_id!r} was not found")
    report.legacy_sha256 = hashlib.sha256(legacy).hexdigest()
    if local_path is None:
        raw = yaml.safe_load(legacy)
        warn_on_retired_sections(raw)
        config = _stored_config(raw)
    else:
        config = load_vault_config(local_path)
        if local_path.read_bytes() != legacy:
            raise ValueError(f"legacy configuration for vault {vault_id!r} changed during the read")
    if config.vault.id != vault_id:
        raise ValueError(f"vault.id {config.vault.id!r} does not match schema {vault_id!r}")
    report.fingerprint_before = config.fingerprint()
    document = stored_config_document(config)
    if _stored_config(document).fingerprint() != report.fingerprint_before:
        raise ValueError(f"vault {vault_id!r} configuration fingerprint does not round-trip")

    table = sql.Identifier(vault_id, "vault_config")
    async with provisioner._plain_connection() as conn, conn.transaction() as transaction:
        await conn.execute(vault_config_table_ddl(vault_id))
        write = await conn.execute(
            sql.SQL(
                "INSERT INTO {} (config) VALUES (%s) ON CONFLICT (singleton) DO NOTHING"
            ).format(table),
            (Jsonb(document),),
        )
        stored = await conn.execute(sql.SQL("SELECT config FROM {}").format(table))
        (saved,) = await stored.fetchone()
        report.fingerprint_after = _stored_config(saved).fingerprint()
        if write.rowcount == 0:
            report.config_action = "already stored"
        else:
            report.config_action = "stored" if apply else "would store"
            if report.fingerprint_after != report.fingerprint_before:
                raise ValueError(f"vault {vault_id!r} configuration fingerprint changed in storage")
        if not apply:
            raise Rollback(transaction)

    if apply and report.config_action == "stored":
        row = await provisioner.read_vault_config(vault_id)
        if row is None:
            raise ValueError(f"vault {vault_id!r} configuration row is missing after commit")
        report.fingerprint_after = _stored_config(row[0]).fingerprint()
        if report.fingerprint_after != report.fingerprint_before:
            raise ValueError(f"vault {vault_id!r} configuration fingerprint differs after commit")
    return report


def _stored_config(document: dict) -> VaultConfig:
    return VaultConfig.model_validate(document, context=STORED_CONFIG_CONTEXT)


async def _run_local(vault_id: str, *, apply: bool) -> int:
    from sage.mcp_init import load_stack_config_or_default, resolve_stack_storage_provisioner
    from sage.vault_management import bound_vault_root

    report = ConversionReport(vault_id, "unknown", "apply" if apply else "dry-run")
    try:
        provisioner = resolve_stack_storage_provisioner(load_stack_config_or_default())
        report.database = provisioner.postgres_config.database
        refuse_reserved_schema(vault_id)
        path = bound_vault_root() / vault_id / "vault_config.yaml"
        await convert_vault(
            provisioner,
            vault_id,
            path.read_bytes,
            source=str(path),
            apply=apply,
            report=report,
            local_path=path,
        )
    except Exception as exc:
        report.error = str(exc)
        return 2
    finally:
        report.print()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--vault", required=True, help="Existing vault id")
    parser.add_argument("--apply", action="store_true", help="Commit the imported configuration")
    args = parser.parse_args(argv)
    return asyncio.run(_run_local(args.vault, apply=args.apply))


if __name__ == "__main__":
    raise SystemExit(main())

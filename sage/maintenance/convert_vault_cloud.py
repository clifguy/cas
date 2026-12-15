"""Run one legacy declaration conversion as a managed maintenance job."""

from __future__ import annotations

import asyncio
import os
from collections.abc import Mapping

from sage.maintenance._cloud_env import config_from_env, truthy
from sage.maintenance.convert_vault import ConversionReport, convert_vault
from sage.storage.postgres.schema import refuse_reserved_schema
from sage.storage_binding import PostgresVaultStorageProvisioner, build_stack_storage_provisioner
from sage.vault_source_document_store import SharePointGraphClient, build_sharepoint_graph_client


async def run_with_bindings(
    env: Mapping[str, str],
    *,
    provisioner: PostgresVaultStorageProvisioner,
    client: SharePointGraphClient,
    report: ConversionReport | None = None,
) -> int:
    """Run a hosted conversion request through bound PostgreSQL and Graph clients."""
    vault_id = env.get("SAGE_CONVERT_VAULT_ID", "").strip()
    apply = truthy(env.get("SAGE_CONVERT_APPLY"), default=False)
    if report is None:
        report = ConversionReport(
            vault_id,
            provisioner.postgres_config.database,
            "apply" if apply else "dry-run",
        )
    try:
        refuse_reserved_schema(vault_id)
        if apply and env.get("SAGE_CONVERT_CONFIRM") != vault_id:
            raise ValueError("SAGE_CONVERT_CONFIRM must exactly retype the vault id")
        await convert_vault(
            provisioner,
            vault_id,
            lambda: client.read_config_bytes(vault_id),
            source=f"SharePoint config item for {vault_id}",
            apply=apply,
            report=report,
            define=env.get("SAGE_CONVERT_DEFINE", "").split(),
        )
    except Exception as exc:
        report.error = str(exc)
        return 2
    finally:
        report.print()
    return 0


async def _run_cloud(env: Mapping[str, str]) -> int:
    from sage.storage.postgres.managed_identity import close_postgres_credential

    report = ConversionReport(
        env.get("SAGE_CONVERT_VAULT_ID", "").strip(),
        "unknown",
        "apply" if truthy(env.get("SAGE_CONVERT_APPLY"), default=False) else "dry-run",
    )
    client = None
    try:
        refuse_reserved_schema(report.vault)
        if report.mode == "apply" and env.get("SAGE_CONVERT_CONFIRM") != report.vault:
            raise ValueError("SAGE_CONVERT_CONFIRM must exactly retype the vault id")
        stack = config_from_env(env)
        report.database = stack.postgres.database
        provisioner = build_stack_storage_provisioner(stack, managed_identity=True)
        client = build_sharepoint_graph_client(stack.document_store, managed_identity=True)
    except Exception as exc:
        report.error = str(exc)
        report.print()
        return 2
    else:
        return await run_with_bindings(env, provisioner=provisioner, client=client, report=report)
    finally:
        if client is not None:
            client.close()
        await close_postgres_credential()


def main() -> int:
    return asyncio.run(_run_cloud(os.environ))


if __name__ == "__main__":
    raise SystemExit(main())

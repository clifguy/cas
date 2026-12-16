"""Run legacy declaration conversion as a managed maintenance job."""

from __future__ import annotations

import asyncio
import os
from collections.abc import Mapping
from dataclasses import dataclass

from sage.maintenance._cloud_env import config_from_env, truthy
from sage.maintenance.convert_vault import ConversionReport, convert_all, convert_vault
from sage.storage.postgres.schema import refuse_reserved_schema
from sage.storage_binding import PostgresVaultStorageProvisioner, build_stack_storage_provisioner
from sage.vault_source_document_store import SharePointGraphClient, build_sharepoint_graph_client


@dataclass(frozen=True)
class _ConversionRequest:
    vault_id: str
    all_vaults: bool
    apply: bool
    first: list[str]
    define: list[str]


def _parse_request(env: Mapping[str, str]) -> _ConversionRequest:
    vault_id = env.get("SAGE_CONVERT_VAULT_ID", "").strip()
    all_flag = env.get("SAGE_CONVERT_ALL", "false")
    if all_flag not in {"true", "false"}:
        raise ValueError("SAGE_CONVERT_ALL must be true or false")
    all_vaults = all_flag == "true"
    apply = truthy(env.get("SAGE_CONVERT_APPLY"), default=False)
    define = env.get("SAGE_CONVERT_DEFINE", "").split()
    first = [name.strip() for name in env.get("SAGE_CONVERT_FIRST", "").split(",") if name.strip()]
    if all_vaults:
        if vault_id or define:
            raise ValueError(
                "SAGE_CONVERT_ALL forbids SAGE_CONVERT_VAULT_ID and SAGE_CONVERT_DEFINE"
            )
        if apply and env.get("SAGE_CONVERT_CONFIRM") != "all":
            raise ValueError("SAGE_CONVERT_CONFIRM must be the literal all")
    else:
        refuse_reserved_schema(vault_id)
        if first:
            raise ValueError("SAGE_CONVERT_FIRST requires SAGE_CONVERT_ALL=true")
        if apply and env.get("SAGE_CONVERT_CONFIRM") != vault_id:
            raise ValueError("SAGE_CONVERT_CONFIRM must exactly retype the vault id")
    return _ConversionRequest(vault_id, all_vaults, apply, first, define)


def _request_report(env: Mapping[str, str]) -> ConversionReport:
    vault_id = env.get("SAGE_CONVERT_VAULT_ID", "").strip()
    return ConversionReport(
        "all" if env.get("SAGE_CONVERT_ALL") == "true" else vault_id,
        "unknown",
        "apply" if truthy(env.get("SAGE_CONVERT_APPLY"), default=False) else "dry-run",
    )


async def _run_request(
    request: _ConversionRequest,
    provisioner: PostgresVaultStorageProvisioner,
    client: SharePointGraphClient,
    report: ConversionReport,
) -> int:
    def source(vault_id: str) -> str:
        return f"SharePoint config item for {vault_id}"

    report.database = provisioner.postgres_config.database
    if request.all_vaults:
        return await convert_all(
            provisioner,
            client.list_vault_ids(),
            client.read_config_bytes,
            source=source,
            apply=request.apply,
            first=request.first,
        )
    await convert_vault(
        provisioner,
        request.vault_id,
        lambda: client.read_config_bytes(request.vault_id),
        source=source(request.vault_id),
        apply=request.apply,
        report=report,
        define=request.define,
    )
    report.print()
    return 0


async def run_with_bindings(
    env: Mapping[str, str],
    *,
    provisioner: PostgresVaultStorageProvisioner,
    client: SharePointGraphClient,
    report: ConversionReport | None = None,
) -> int:
    """Run a hosted conversion request through bound PostgreSQL and Graph clients."""
    report = report if report is not None else _request_report(env)
    try:
        return await _run_request(_parse_request(env), provisioner, client, report)
    except Exception as exc:
        report.error = str(exc)
        report.print()
        return 2


async def _run_cloud(env: Mapping[str, str]) -> int:
    from sage.storage.postgres.managed_identity import close_postgres_credential

    report = _request_report(env)
    client = None
    try:
        request = _parse_request(env)
        stack = config_from_env(env)
        report.database = stack.postgres.database
        provisioner = build_stack_storage_provisioner(stack, managed_identity=True)
        client = build_sharepoint_graph_client(stack.document_store, managed_identity=True)
        return await _run_request(request, provisioner, client, report)
    except Exception as exc:
        report.error = str(exc)
        report.print()
        return 2
    finally:
        if client is not None:
            client.close()
        await close_postgres_credential()


def main() -> int:
    return asyncio.run(_run_cloud(os.environ))


if __name__ == "__main__":
    raise SystemExit(main())

"""Preview or record hosted Office baselines after confirming the vault."""

import asyncio
import os
import sys

from sage.maintenance._cloud_env import config_from_env as _config_from_env
from sage.maintenance._cloud_env import truthy
from sage.maintenance._internal import resolve_vault_config
from sage.maintenance.source_baseline import record_baseline
from sage.models.abstraction_evidence import reprocessing_reason


async def _run_cloud(vault_id, apply, accept_changed, reason) -> int:
    from sage.mcp_init import (
        close_vault_services,
        close_vault_services_after_failure,
        initialize_services,
        resolve_stack_abstraction_provider,
        resolve_stack_storage_provisioner,
        set_stack_config,
    )
    from sage.storage.postgres.managed_identity import close_postgres_credential

    stack = _config_from_env(os.environ)
    set_stack_config(stack)
    try:
        config = await resolve_vault_config(resolve_stack_storage_provisioner(stack), vault_id)
        if config is None:
            print("Unknown vault", file=sys.stderr)
            return 2
        services = await initialize_services(
            config, abstraction_provider=resolve_stack_abstraction_provider(stack)
        )
        try:
            result = await record_baseline(
                graph_store=services.graph_store,
                ingestion_service=services.ingestion_service,
                apply=apply,
                accept_changed=accept_changed,
                reason=reason,
            )
        except BaseException:
            await close_vault_services_after_failure(services)
            raise
        await close_vault_services(services)
        return result
    finally:
        await close_postgres_credential()


def main() -> int:
    def read(name: str) -> str:
        return os.environ.get("SAGE_BASELINE_" + name, "").strip()

    vault_id = read("VAULT_ID")
    target = read("ACCEPT_CHANGED")
    if not vault_id or read("CONFIRM") != vault_id or target not in ("", "accept-changed"):
        print("Confirm the vault id and supply accept-changed or a blank target.", file=sys.stderr)
        return 2
    try:
        reason = reprocessing_reason(read("REASON")) if target or read("REASON") else None
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 2
    return asyncio.run(
        _run_cloud(vault_id, truthy(read("APPLY"), default=False), bool(target), reason)
    )


if __name__ == "__main__":
    sys.exit(main())

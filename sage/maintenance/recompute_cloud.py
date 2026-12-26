"""Hosted recomputation request and service lifetime."""

import asyncio
import os
import sys
from datetime import date

from sage.maintenance._cloud_env import config_from_env as _config_from_env
from sage.maintenance._cloud_env import truthy
from sage.maintenance._internal import resolve_vault_config
from sage.maintenance.recompute_bulk import CountingProvider, recompute_bulk, validate


async def _run_cloud(vault_id, **kwargs) -> int:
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
        counter = CountingProvider(resolve_stack_abstraction_provider(stack))
        services = await initialize_services(config, abstraction_provider=counter)
        try:
            result = await recompute_bulk(
                graph_store=services.graph_store,
                ingestion_service=services.ingestion_service,
                counter=counter,
                **kwargs,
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
        return os.environ.get("SAGE_RECOMPUTE_" + name, "").strip()

    if not os.environ.get("ABSTRACTION_MODEL", "").strip():
        print("ABSTRACTION_MODEL is required.", file=sys.stderr)
        return 2
    vault_id = read("VAULT_ID")
    if not vault_id or read("CONFIRM") != vault_id:
        print("Retype the vault id to confirm.", file=sys.stderr)
        return 2
    try:
        types, sep, cutoff = read("TYPES").partition(" before=")
        source_types = {x.strip() for x in types.split(",")}
        raw_date = read("READ_BEFORE")
        if sep and (not cutoff or raw_date and raw_date != cutoff):
            raise ValueError("Specify a single before date.")
        read_before = date.fromisoformat(cutoff or raw_date) if cutoff or raw_date else None
        apply = truthy(read("APPLY"), default=False)
        limit = int(read("LIMIT")) if read("LIMIT") else None
        reason = validate(source_types, limit, apply, read("REASON"))
    except ValueError as exc:
        print(exc, file=sys.stderr)
        return 2
    return asyncio.run(
        _run_cloud(
            vault_id,
            source_types=source_types,
            read_before=read_before,
            limit=limit,
            apply=apply,
            reason=reason,
        )
    )


if __name__ == "__main__":
    sys.exit(main())

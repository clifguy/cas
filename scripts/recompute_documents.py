"""Preview or run selective recomputation for a local vault.

Stop the local SAGE server before executing. The script loads its own
abstraction model and running two copies can exhaust memory. A preview
uses no model. Run with python -m scripts.recompute_documents.
"""

import argparse
import asyncio
import sys
from datetime import date

from sage.adapters.stubs import StubAbstractionProvider, StubEmbeddingProvider
from sage.maintenance.recompute_bulk import TYPES, CountingProvider, recompute_bulk, validate
from sage.mcp_init import (
    bind_process_stack_config,
    close_vault_services,
    close_vault_services_after_failure,
    initialize_services,
    resolve_stack_abstraction_provider,
)
from sage.vault_management import load_vault_config_by_id


async def run(args) -> int:
    stack = bind_process_stack_config()
    config = await load_vault_config_by_id(args.vault_id)
    if config is None:
        print("Unknown vault", file=sys.stderr)
        return 2
    provider = (
        resolve_stack_abstraction_provider(stack)
        if args.execute and config.abstraction.enabled
        else StubAbstractionProvider()
    )
    counter = CountingProvider(provider)
    services = await initialize_services(
        config,
        abstraction_provider=counter,
        embedding_provider=None if args.execute else StubEmbeddingProvider(),
    )
    try:
        result = await recompute_bulk(
            graph_store=services.graph_store,
            ingestion_service=services.ingestion_service,
            counter=counter,
            source_types=set(args.source_type),
            read_before=args.read_before,
            limit=args.limit,
            reason=args.reason,
            apply=args.execute,
        )
    except BaseException:
        await close_vault_services_after_failure(services)
        raise
    await close_vault_services(services)
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("vault_id")
    parser.add_argument("--source-type", action="append", choices=sorted(TYPES), required=True)
    parser.add_argument("--read-before", type=date.fromisoformat)
    parser.add_argument("--limit", type=int)
    parser.add_argument("--reason")
    parser.add_argument("--execute", action="store_true")
    args = parser.parse_args()
    try:
        args.reason = validate(args.source_type, args.limit, args.execute, args.reason)
    except ValueError as exc:
        parser.error(str(exc))
    return asyncio.run(run(args))


if __name__ == "__main__":
    sys.exit(main())

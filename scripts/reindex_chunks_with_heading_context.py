#!/usr/bin/env python3
"""Re-index stored authored passages under bounded deterministic discovery policy.

Does not reproject or abstract. Authored content and stable addresses remain intact;
readable and keyword scope publish before bounded embedding increments. The source
ledger retains admitted work through retries, and completed repeated runs are no-ops.
An explicit --reprocessing-decision records operator authority for expanded scope.
The document adapter version remains the one that shaped its stored passages.

The historical --batch-size argument is retained as a compatibility hint; shared
policy's max_in_flight remains the dispatch ceiling. No source-specific scheduler
or provider tuning is introduced.

Usage::

    .venv/bin/python -m scripts.reindex_chunks_with_heading_context VAULT_ID
    .venv/bin/python -m scripts.reindex_chunks_with_heading_context VAULT_ID --execute
    .venv/bin/python -m scripts.reindex_chunks_with_heading_context VAULT_ID --execute \
        --reprocessing-decision "Owner requested expanded selection"

Only an explicit execute invocation writes. Each document is read again when the
script reaches it, and is taken over and written only as it was read. One that is
edited, archived or processed by other work after that read is named and skipped,
and nothing of the other change is undone. So is one whose abstract is pending or
running, or whose passages have an accepted rebuild that has not finished. A skip is
not a failure: run the script again once the other work has settled, and use
recompute_pipeline to finish a rebuild that failed.

Each document ends as re-indexed, unchanged, skipped or failed, and the summary
counts all four. An error on one document is reported with its id and does not stop
the others. The exit status is 1 if any document failed, 0 if none did, and 2 if the
vault has no configuration.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone

from sage.adapters.interfaces import (
    AbstractionUnderwayError,
    EmbeddingScopeChangedError,
    ProcessingOvertakenError,
)
from sage.mcp_init import bind_process_stack_config, initialize_services
from sage.models.schemas import Document
from sage.services.selective_embedding import StaleAttemptError, reindex_passages
from sage.vault_management import load_vault_config_by_id


def _truncate(s: str | None, n: int) -> str:
    if not s:
        return ""
    return s if len(s) <= n else s[: n - 1] + "…"


async def reindex_with_services(
    *,
    graph,
    store,
    embedder,
    configuration_for: Callable[[Document], Awaitable[dict]],
    execute: bool,
    batch_size: int,
    label: str = "vault",
    reprocessing_decision: str | None = None,
) -> int:
    """Re-index every chunk in the given vault services.

    Factored out from ``reindex_vault`` so tests can supply stub services
    (graph store, content store, embedding provider) without exercising
    the full production initialization path.

    Every planned document ends as re-indexed, unchanged, skipped or failed. An
    error on one is reported and the rest are still done. Returns 1 if any
    document failed and 0 otherwise.
    """
    store.bind_processing_store(graph)
    documents = await graph.list_all_documents()

    plan: list[tuple[object, int]] = []  # (doc, chunk_count)
    skipped_no_chunks = 0

    for doc in documents:
        chunks = await store.get_all_chunks(doc.id)
        if not chunks:
            skipped_no_chunks += 1
            continue
        plan.append((doc, len(chunks)))

    total_chunks = sum(n for _, n in plan)
    print(f"Vault: {label}")
    print(f"Total documents: {len(documents)}")
    print(f"  skipped (no chunks): {skipped_no_chunks}")
    print(f"  to re-index: {len(plan)} document(s), {total_chunks} chunk(s)")

    if not plan:
        print("Nothing to do.")
        return 0

    for doc, n in plan[:10]:
        print(
            f"  {doc.id:36s}  {doc.source_type:8s}  {_truncate(doc.title, 40):40s}  chunks={n:5d}"
        )
    if len(plan) > 10:
        print(f"  ... and {len(plan) - 10} more")

    if not execute:
        print("\n(dry-run; pass --execute to apply)")
        return 0

    print("\nApplying...")
    started = datetime.now(timezone.utc)
    n_done = n_unchanged = n_skipped = 0
    failures: list[tuple[str, str]] = []  # (document id, error)
    for i, (planned, _expected_chunks) in enumerate(plan, 1):
        label = f"[{i:4d}/{len(plan)}]  {planned.id}  {_truncate(planned.title, 40):40s}  "
        try:
            # The row before the passages: if a rebuild publishes between the two
            # reads, the row is the older one and the write is refused.
            doc = await graph.get_document(planned.id)
            if doc is None:
                n_skipped += 1
                print(f"{label}skipped: the document no longer exists")
                continue
            chunks = await store.get_all_chunks(doc.id)
            if not chunks:
                # Could happen if chunks were removed between plan and apply.
                n_skipped += 1
                print(f"{label}(no chunks)")
                continue
            changed = await reindex_passages(
                store,
                embedder,
                doc,
                chunks,
                configuration=await configuration_for(doc),
                decision=reprocessing_decision,
                spare_abstraction=True,
                unchanged_since_read=True,
            )
        # Skips first: each is a RuntimeError, which the handler below also catches.
        except (AbstractionUnderwayError, ProcessingOvertakenError, StaleAttemptError) as exc:
            n_skipped += 1
            print(f"{label}skipped: {exc}")
            continue
        except Exception as exc:
            error = repr(exc)
            if isinstance(exc, EmbeddingScopeChangedError):
                error += "; pass --reprocessing-decision with a reason"
            failures.append((planned.id, error))
            print(f"{label}FAILED: {error}")
            continue

        if changed:
            n_done += 1
        else:
            n_unchanged += 1
        print(f"{label}chunks={len(chunks):5d}  {'updated' if changed else 'unchanged'}")

    elapsed = datetime.now(timezone.utc) - started
    print(
        f"\nDone. {n_done} document(s) re-indexed, {n_unchanged} unchanged, "
        f"{n_skipped} skipped, {len(failures)} failed, in {elapsed.total_seconds():.1f}s."
    )
    for document_id, error in failures:
        print(f"  failed: {document_id}  {error}")
    if n_skipped:
        print(
            "Run this again once the other work on the skipped documents has settled. "
            "recompute_pipeline finishes a rebuild that failed."
        )
    if failures:
        print(
            "Run this again to retry the failed documents. One that keeps failing can be "
            "rebuilt with recompute_pipeline."
        )

    # Reclaim the dead-tuple bloat the bulk re-index above generated: each
    # index_chunks call is a delete-then-insert, and optimize's VACUUM
    # reclaims the superseded rows.
    try:
        print("\nReclaiming content-store bloat...")
        opt_started = datetime.now(timezone.utc)
        await store.optimize(cleanup_older_than=timedelta(0))
        opt_elapsed = datetime.now(timezone.utc) - opt_started
        print(f"Reclaim done in {opt_elapsed.total_seconds():.1f}s.")
    except Exception as exc:
        print(f"Reclaim step failed (non-fatal): {exc!r}", file=sys.stderr)

    return 1 if failures else 0


async def reindex_vault(
    vault_id: str,
    *,
    execute: bool,
    batch_size: int,
    reprocessing_decision: str | None = None,
) -> int:
    """Plan and (optionally) apply re-indexing for a vault. Production entry.

    Constructs services with a stub abstraction provider so this script
    does not double-load the Qwen3 model alongside any running MCP server
    (RAM budget per CLAUDE.md: ~38 GB with one Qwen3 instance loaded).
    Abstraction is not invoked anywhere in the re-index flow.
    """
    from sage.adapters.stubs import StubAbstractionProvider

    bind_process_stack_config()
    config = await load_vault_config_by_id(vault_id)
    if config is None:
        print(f"vault config not found: vault {vault_id!r}", file=sys.stderr)
        return 2

    services = await initialize_services(
        config,
        abstraction_provider=StubAbstractionProvider(),
    )

    try:
        return await reindex_with_services(
            graph=services.graph_store,
            store=services.content_store,
            # NomicEmbeddingProvider constructed by initialize_services.
            embedder=services.ingestion_service._embedding,
            configuration_for=services.ingestion_service.passage_configuration,
            execute=execute,
            batch_size=batch_size,
            label=vault_id,
            reprocessing_decision=reprocessing_decision,
        )
    finally:
        await services.graph_store.close()


def main() -> None:
    parser = argparse.ArgumentParser(
        description=(
            "Re-index existing chunks with heading-context embedding. "
            "See script docstring for full details."
        )
    )
    parser.add_argument("vault_id", help="Vault id (e.g. example_vault)")
    parser.add_argument(
        "--execute",
        action="store_true",
        help="Apply the re-index. Without this flag, runs in dry-run mode.",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=64,
        help="Compatibility hint (default: 64); discovery policy bounds actual dispatch.",
    )
    parser.add_argument(
        "--reprocessing-decision",
        help=(
            "Explicit reason for expanding/resetting the current source allowance; "
            "omitted for retry."
        ),
    )
    args = parser.parse_args()

    rc = asyncio.run(
        reindex_vault(
            args.vault_id,
            execute=args.execute,
            batch_size=args.batch_size,
            reprocessing_decision=args.reprocessing_decision,
        )
    )
    raise SystemExit(rc)


if __name__ == "__main__":
    main()

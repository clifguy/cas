"""Record evidence for Office documents retained before fingerprinting."""

import hashlib
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from sage.api.errors import SourceFileNotFoundError, VaultSourceStoreUnavailableError
from sage.models.abstraction_evidence import reprocessing_reason
from sage.services import retained_copy as copies
from sage.services.ingestion import _run_projection
from sage.services.source_io import run_source_work


async def _compare(service, doc, path) -> str:
    adapter = service._adapters.get(doc.source_type)
    if not adapter or adapter.VERSION != doc.adapter_version:
        return "not comparable"
    config = service._merge_adapter_config(doc.source_type, doc.adapter_config)
    projection = await _run_projection(adapter, path, config)
    result = await service.compare_passages(doc.id, projection)
    return {"different": "differs", "same": "same", "none stored": "not comparable"}[result]


async def _baseline(doc, graph, service, store, apply, accept_changed, reason) -> tuple[str, str]:
    expected = copies.expected(doc)
    previous = await graph.retained_package(doc.id)
    if previous and previous.get("stored_hash") == expected and previous.get("fingerprint"):
        return "already recorded", "skipped"
    root = Path(service._config.vault.storage_root).expanduser().resolve()
    args = service._config.vault.id, root, doc.source_path
    if not doc.source_path or await run_source_work(
        lambda: store.source_is_symlink(*args) or store.source_is_out_of_root(*args)
    ):
        return "unreadable (unsafe or absent path)", "failed"
    async with service._project_source(store, root, doc.source_path) as path:

        def inspect() -> tuple[str, tuple[str | None, str | None]]:
            with path.open("rb") as f:
                digest = "sha256:" + hashlib.file_digest(f, "sha256").hexdigest()
            return digest, copies.inspect_package(path)

        observed, (fingerprint, cause) = await run_source_work(inspect)
        changed = observed != expected
        if fingerprint is None:
            if cause and cause.startswith(("bytes before", "bytes after")):
                return f"hash only ({cause})", "refused" if changed else "verified"
            return f"unreadable ({cause})", "failed"
        entry = {"stored_hash": expected, "fingerprint": fingerprint}
        label = "verified"
        if changed:
            comparison = await _compare(service, doc, path)
            label = f"changed, text {comparison}"
            if comparison == "differs" or not accept_changed:
                return label, "refused"
            entry["accepted"] = {
                "observed_hash": observed,
                "reason": reason,
                "at": datetime.now(timezone.utc).isoformat(),
            }
    if not apply:
        return label, "would record"
    if not await graph.record_retained_package(doc.id, entry):
        return label + " (record changed)", "failed"
    await graph.clear_reprojection_skip(doc.id)
    return label, "recorded"


async def record_baseline(
    *, graph_store, ingestion_service, apply=False, accept_changed=False, reason=None
) -> int:
    """Preview by default. Only an explicitly accepted difference may become evidence."""
    from sage.mcp_init import get_stack_config, resolve_stack_vault_source_store

    if accept_changed:
        reason = reprocessing_reason(reason or "")
    store = resolve_stack_vault_source_store(get_stack_config())
    if store.has_local_tree:
        print("This operation requires a remote document store.")
        return 2
    totals = Counter()
    for doc in sorted(await graph_store.list_all_documents(), key=lambda d: d.id):
        if doc.source_type not in copies.OFFICE:
            continue
        try:
            label, outcome = await _baseline(
                doc, graph_store, ingestion_service, store, apply, accept_changed, reason
            )
        except VaultSourceStoreUnavailableError:
            print(f"{doc.id} store unavailable, stopping")
            return 1
        except Exception as exc:
            label, outcome = f"operation failed ({type(exc).__name__})", "failed"
            if isinstance(exc, (OSError, ValueError, SourceFileNotFoundError)):
                label = f"unreadable ({type(exc).__name__})"
        print(doc.id, label, outcome, flush=True)
        totals[outcome] += 1
    print("Totals", dict(totals))
    return int(bool(totals["failed"] or totals["refused"]))

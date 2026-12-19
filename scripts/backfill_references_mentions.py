#!/usr/bin/env python3
"""Backfill edges from inline identifier mentions.

Ingestion resolves mentions of vault-resident artifacts by canonical identifiers
(such as CAS-ADR-NNN, T-NNNN, and F-N). This command scans existing active
documents using the same planner and writer as ingestion. Rules write or stage
their configured edge type at the assigned tier. Repeating the command
preserves existing edges and candidates.

A failed write is logged, counted and listed in the audit without stopping
the run. The exit code is 0 when no write failed and 1 when at least one did.

Usage::

    .venv/bin/python scripts/backfill_references_mentions.py
    .venv/bin/python scripts/backfill_references_mentions.py --execute
    .venv/bin/python scripts/backfill_references_mentions.py --vault cas --limit 5
    .venv/bin/python scripts/backfill_references_mentions.py --doc-type adr
    .venv/bin/python scripts/backfill_references_mentions.py --reconcile --execute

Dry-run is the default; pass ``--execute`` to write edges.

Plain backfill fills missing edges or candidates. The reconcile sweep
repairs inferred references and deletes those whose targets the body no longer
resolves to. Manual edges are preserved (CAS-ADR-019).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
from collections import Counter
from dataclasses import asdict, dataclass, field
from pathlib import Path

# Ensure project root on path when run directly
ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


from sage.adapters.stubs import (  # noqa: E402
    StubAbstractionProvider,
    StubEmbeddingProvider,
)
from sage.config import VaultConfig  # noqa: E402
from sage.mcp_init import (  # noqa: E402
    bind_process_stack_config,
    initialize_services,
)
from sage.models.enums import RationaleKind  # noqa: E402
from sage.services.edge_inference_rules import inference_write_warning  # noqa: E402
from sage.services.identifier_mention_inference import (  # noqa: E402
    MentionCacheKey,
    PlannedIdentifierMention,
    plan_identifier_mention_edges,
    plan_reference_reconcile,
    plan_reference_repair_targets,
    write_identifier_mention,
)
from sage.services.passage_split import join_passages  # noqa: E402
from sage.vault_management import load_vault_config_by_id  # noqa: E402


@dataclass
class DocReport:
    document_id: str
    title: str
    doc_type: str | None
    edges_planned: int
    edge_targets: list[tuple[str, str]] = field(default_factory=list)
    # (identifier_literal, target_doc_id)
    # Only reconciliation deletes stale inferred edges.
    targets_deleted: list[str] = field(default_factory=list)
    targets_created: list[str] = field(default_factory=list)
    targets_failed: list[dict[str, str]] = field(default_factory=list)


async def _load_vault_config(vault_id: str) -> VaultConfig:
    config = await load_vault_config_by_id(vault_id)
    if config is None:
        raise FileNotFoundError(f"Vault config not found: vault {vault_id!r}")
    return config


async def _enumerate_active_documents(services, *, doc_type: str | None, limit: int | None) -> list:
    filters: dict[str, object] = {"lifecycle_status": "active"}
    if doc_type:
        filters["doc_type"] = doc_type
    page_size = 100
    offset = 0
    out: list = []
    while True:
        docs, total = await services.graph_store.query_documents(
            filters=filters, limit=page_size, offset=offset
        )
        out.extend(docs)
        if limit is not None and len(out) >= limit:
            return out[:limit]
        if offset + page_size >= total:
            return out
        offset += page_size


async def _create_planned_edge(
    services, plan: PlannedIdentifierMention, report: DocReport | None = None
) -> bool:
    try:
        return await write_identifier_mention(
            plan, services.graph_store, services.graph_ops_service
        )
    except Exception as error:
        warning = inference_write_warning(
            plan.source_doc_id, plan.target_doc_id, plan.edge_type, error
        )
        logging.getLogger(__name__).warning(
            "Backfill skipped %s -> %s (%s, %s): %s",
            warning.source,
            warning.target,
            warning.edge_type,
            warning.reason,
            warning.detail,
        )
        if report is not None:
            report.targets_failed.append(
                {
                    "target": warning.target,
                    "edge_type": warning.edge_type,
                    "reason": warning.reason,
                    "detail": warning.detail,
                }
            )
        return False


async def _process_document(
    services,
    doc,
    *,
    edge_inference_cfg: dict,
    resolution_states: frozenset[str],
    cache: dict[MentionCacheKey, str | None],
    execute: bool,
    reconcile: bool = False,
) -> DocReport:
    chunks = await services.content_store.get_all_chunks(doc.id)
    body_text = join_passages(chunks, separator="\n")
    plan_args = dict(
        source_doc_id=doc.id,
        body_text=body_text,
        edge_inference_config=edge_inference_cfg,
        graph_store=services.graph_store,
        resolution_states=resolution_states,
        resolution_cache=cache,
    )
    planned = await plan_identifier_mention_edges(
        **plan_args,
        registry=services.graph_ops_service._edge_type_registry,
    )
    if reconcile:
        repair_targets = await plan_reference_repair_targets(**plan_args)
        planned = [p for p in planned if p.edge_type == "references"]
    report = DocReport(
        document_id=doc.id,
        title=doc.title,
        doc_type=doc.doc_type,
        edges_planned=len(planned),
        edge_targets=[(p.identifier, p.target_doc_id) for p in planned],
    )

    if reconcile:
        # Repair sweep: the create-only path leaves a stale wrong-target edge
        # in place, so reconcile against the freshly planned target set --
        # delete inferred edges the plan dropped, create the ones it added.
        # Manual edges are never touched (CAS-ADR-019 provenance gate).
        existing = await services.graph_store.get_edges_by_source(doc.id, "references")
        plan_by_target = {p.target_doc_id: p for p in planned}
        inferred_edge_by_target = {
            e.target_id: e for e in existing if e.rationale_kind == RationaleKind.REFERENCES_MENTION
        }
        to_delete, to_create = plan_reference_reconcile(
            existing, (plan.target_doc_id for plan in repair_targets)
        )
        to_create &= plan_by_target.keys()
        report.targets_deleted = sorted(to_delete)
        if execute:
            for tgt in to_delete:
                edge = inferred_edge_by_target.get(tgt)
                if edge is not None:
                    await services.graph_store.delete_edge(edge.id)
            for tgt in sorted(to_create):
                if await _create_planned_edge(services, plan_by_target[tgt], report):
                    report.targets_created.append(tgt)
        else:
            report.targets_created = sorted(to_create)
        return report

    if execute and planned:
        for p in planned:
            if await _create_planned_edge(services, p, report):
                report.targets_created.append(p.target_doc_id)
    return report


async def run(args: argparse.Namespace) -> int:
    os.environ.setdefault("SAGE_TEST_STUB_PROVIDERS", "1")
    bind_process_stack_config()
    config = await _load_vault_config(args.vault)
    services = await initialize_services(
        config,
        embedding_provider=StubEmbeddingProvider(),
        abstraction_provider=StubAbstractionProvider(),
    )
    cache: dict[MentionCacheKey, str | None] = {}
    reports: list[DocReport] = []
    by_pattern: Counter[str] = Counter()
    try:
        docs = await _enumerate_active_documents(services, doc_type=args.doc_type, limit=args.limit)
        print(
            f"[backfill] {args.vault}: scanning {len(docs)} active document(s)"
            f"{' (dry-run)' if not args.execute else ' (executing)'}"
        )
        for doc in docs:
            report = await _process_document(
                services,
                doc,
                edge_inference_cfg=config.edge_inference,
                resolution_states=config.lifecycle.supersession_surviving_states(),
                cache=cache,
                execute=args.execute,
                reconcile=args.reconcile,
            )
            touched = report.edges_planned or report.targets_deleted or report.targets_created
            if touched:
                reports.append(report)
                for ident, _ in report.edge_targets:
                    by_pattern[ident.split("-")[0] + "-*"] += 1
        failed = sum(len(r.targets_failed) for r in reports)
        summary = {
            "vault": args.vault,
            "execute": args.execute,
            "reconcile": args.reconcile,
            "doc_type_filter": args.doc_type,
            "documents_scanned": len(docs),
            "documents_with_mentions": len(reports),
            "edges_planned_total": sum(r.edges_planned for r in reports),
            "edges_deleted_total": sum(len(r.targets_deleted) for r in reports),
            "edges_created_total": sum(len(r.targets_created) for r in reports),
            "edges_failed_total": failed,
            "by_pattern": dict(by_pattern),
        }
        print("[backfill] summary:")
        print(json.dumps(summary, indent=2))
        if args.audit:
            audit_path = Path(args.audit)
            audit_path.write_text(
                json.dumps(
                    {"summary": summary, "documents": [asdict(r) for r in reports]},
                    indent=2,
                ),
                encoding="utf-8",
            )
            print(f"[backfill] audit JSON written to {audit_path}")
        if failed:
            documents = sum(bool(r.targets_failed) for r in reports)
            print(
                f"[backfill] FAILED: {failed} write(s) failed in {documents} document(s). "
                "Re-run the same command to retry them.",
                file=sys.stderr,
            )
            return 1
        return 0
    finally:
        await services.graph_store.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else "")
    parser.add_argument("--vault", default="cas", help="Vault id (default: cas)")
    parser.add_argument(
        "--doc-type",
        default=None,
        help="Restrict scan to one doc_type (e.g., adr, ticket).",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Stop after N active documents (for testing).",
    )
    parser.add_argument(
        "--execute",
        action="store_true",
        help="Write edges. Default is dry-run.",
    )
    parser.add_argument(
        "--reconcile",
        action="store_true",
        help=(
            "Repair mode: in addition to creating missing edges, delete "
            "inferred (references_mention) edges whose target the current "
            "config no longer resolves the body to. Manual edges are never "
            "touched. Combine with --execute to write; default stays dry-run."
        ),
    )
    parser.add_argument(
        "--audit",
        default=None,
        help="Optional path to write a JSON audit log of every planned edge.",
    )
    args = parser.parse_args()
    return asyncio.run(run(args))


if __name__ == "__main__":
    raise SystemExit(main())

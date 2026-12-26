"""Select older or incomplete readings and report what a sequential run accomplished."""

from collections import Counter
from datetime import date

from sage.api.errors import (
    ProcessingAllowanceUnavailableError,
    RecomputePipelineAlreadyInFlightError,
)
from sage.maintenance import reabstract_bulk as sweep
from sage.models.abstraction_evidence import reprocessing_reason
from sage.models.coverage import TEXT_RECOGNITION_FAILED
from sage.models.enums import TERMINAL_PIPELINE_STATUS_VALUES
from sage.services.ingestion import _LOST_VECTOR_LIMITATIONS, _projected_before

SPENT = "abstract_not_regenerated_allowance_spent"
TYPES = frozenset({"pdf", "docx", "pptx", "xlsx"})


class CountingProvider:
    """Count calls at dispatch, including retries that raise."""

    def __init__(self, provider) -> None:
        self.provider = provider
        self.calls = 0

    async def generate_abstract(self, *args, **kwargs) -> str:
        self.calls += 1
        return await self.provider.generate_abstract(*args, **kwargs)

    def __getattr__(self, name) -> object:
        return getattr(self.provider, name)


def validate(source_types, limit, apply, reason) -> str | None:
    if not source_types or not set(source_types) <= TYPES:
        raise ValueError("Select one or more of pdf, docx, pptx and xlsx.")
    if limit is not None and limit < 1:
        raise ValueError("Limit must be positive.")
    return reprocessing_reason(reason or "") if apply or reason else None


def problems(doc) -> set[str]:
    coverage = doc.processing_coverage
    issues = set(_LOST_VECTOR_LIMITATIONS.intersection(coverage.passage_embeddings.limitations))
    if SPENT in coverage.abstraction_evidence.limitations:
        issues.add(SPENT)
    if TEXT_RECOGNITION_FAILED in coverage.projection.limitations:
        issues.add(TEXT_RECOGNITION_FAILED)
    return issues


def _failed(doc) -> bool:
    return doc.pipeline_status == "failed" or bool(problems(doc))


async def select_documents(graph, service, source_types, read_before: date | None = None) -> list:
    """Take an ordered snapshot before changes can affect the page offsets."""
    versions = {
        kind: tuple(map(int, adapter.VERSION.split(".")))
        for kind, adapter in service.registered_adapters.items()
        if kind in source_types
    }
    excluded = service._config.lifecycle.terminal_states()
    selected = {}
    offset = 0
    while True:
        page, total = await graph.query_documents(
            filters={}, offset=offset, limit=500, default_exclude_failed=False
        )
        for doc in page:
            if doc.source_type not in source_types or doc.lifecycle_status in excluded:
                continue
            if read_before and doc.projected_at and doc.projected_at.date() >= read_before:
                continue
            if (
                _failed(doc)
                or doc.pipeline_status == "abstraction_interrupted"
                or doc.source_type not in versions
                or _projected_before(doc.adapter_version, versions[doc.source_type])
            ):
                selected[doc.id] = doc
        offset += len(page)
        if not page or offset >= total:
            break
    return sorted(selected.values(), key=lambda d: (_failed(d), d.id))


def _preview(service, docs, limit) -> None:
    planned = docs[:limit]
    n = len(planned)
    print(f"Selected={len(docs)} planned={n} failures={sum(map(_failed, docs))}")
    versions = Counter((d.source_type, d.adapter_version or "unknown") for d in docs)
    for (kind, version), count in sorted(versions.items()):
        print(f"{kind} reader={version} count={count}")
    if not service._config.abstraction.enabled:
        print("Abstraction disabled. No abstracts will be generated. Upper bounds abstracts=0.")
        return
    bounds = service._abstract_limits()
    print("Upper bounds for this selection")
    for label, count in (("Per attempt", n), ("Hosted with retry", 2 * n)):
        print(
            f"{label}: abstracts={count} input={count * bounds['max_input']} "
            f"output={count * bounds['max_output']} calls={count * bounds['max_calls']}"
        )
    summaries = [doc.processing_coverage.inspection.selection_summary for doc in planned]
    estimate = sum(s.selected_tokens for s in summaries if s)
    print(f"Input token estimate={estimate} unknown={summaries.count(None)}")


def _result(doc, status) -> tuple[str, str, int]:
    if doc is None:
        return "failed", "missing", 0
    issues = problems(doc)
    generated = int(status == "abstraction_complete" and SPENT not in issues)
    if issues:
        detail = ", ".join(sorted(issues))
        if issues.intersection({SPENT, "embedding_consumed"}):
            detail += " (new reason needed)"
        return "failed", detail, generated
    if status in ("abstraction_complete", "abstraction_skipped"):
        return "changed", "", generated
    if status == "failed":
        return "failed", getattr(doc, "pipeline_error", None) or "pipeline failed", 0
    return "failed", status, 0


async def recompute_bulk(
    *,
    graph_store,
    ingestion_service,
    source_types,
    read_before=None,
    limit=None,
    apply=False,
    reason=None,
    counter=None,
) -> int:
    """Preview by default. A refusal before dispatch preserves a slot in the run."""
    reason = validate(source_types, limit, apply, reason)
    service = ingestion_service
    docs = await select_documents(graph_store, service, source_types, read_before)
    _preview(service, docs, limit)
    if read_before:
        print(
            "A failed run may advance the reading date. Keep the failure list and "
            "preview without the cutoff to find outstanding work."
        )
    if not apply:
        return 0
    totals = Counter()
    generated = used = stalls = 0
    initial = counter.calls if counter else 0
    for doc in docs:
        if limit is not None and used >= limit:
            break
        print("Beginning", doc.id, flush=True)
        outcome, detail = "skipped", "already in flight"
        try:
            current = await graph_store.get_document(doc.id)
            if current is None:
                detail = "gone"
            elif current.lifecycle_status in service._config.lifecycle.terminal_states():
                detail = "terminal lifecycle"
            elif (
                current.pipeline_status in TERMINAL_PIPELINE_STATUS_VALUES
                and not service.is_processing(doc.id)
            ):
                response = await service.recompute_pipeline(
                    doc.id, reprocessing_decision=reason, only_if_changed=True
                )
                if response["status"] == "recognition_failed":
                    outcome, detail = "failed", "text recognition failed"
                elif response["status"] == "unchanged":
                    used += 1
                    outcome, detail = "unchanged", ""
                    stalls = 0
                else:
                    used += 1
                    status = await sweep._wait_for_terminal(
                        graph_store, service, doc.id, sweep._POLL_INTERVAL_SECONDS
                    )
                    stalls = sweep.consecutive_stalls(stalls, status)
                    settled = await graph_store.get_document(doc.id)
                    outcome, detail, count = _result(settled, status)
                    generated += count
        except RecomputePipelineAlreadyInFlightError:
            pass
        except ProcessingAllowanceUnavailableError as exc:
            cause = exc.detail["reason"]
            detail = f"{exc.code} {cause}"
            if cause in ("spent", "changed"):
                detail += " (new reason needed)"
            outcome = "failed"
        except Exception as exc:
            outcome, detail = "failed", getattr(exc, "code", type(exc).__name__)
        totals[outcome] += 1
        print(doc.id, outcome, detail, flush=True)
        if stalls >= 2:
            print("Two documents did not settle. Stopping.")
            break
    calls = counter.calls - initial if counter else 0
    print(
        *(f"{key}={totals[key]}" for key in ("changed", "unchanged", "skipped", "failed")),
        f"generated={generated} calls={calls}",
    )
    return int(bool(totals["failed"]))

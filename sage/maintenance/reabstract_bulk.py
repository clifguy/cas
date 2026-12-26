"""Bulk reabstract sweep selected by pipeline status (out-of-band operator tool).

Recovery tool for the stranded-abstract scenario: an abstraction-provider
outage, a credit exhaustion, or a model misconfiguration fails a large batch
mid-ingest and leaves every affected document at a terminal ``failed`` pipeline
status. Content, chunks, and embeddings survive intact -- only the abstract is
missing -- but a failed-pipeline document is excluded from scoring retrieval, so
the records go silently absent while the vault keeps answering queries normally.

No existing lever covers the case. The deferred-abstract sweep enumerates
``abstraction_skipped`` only; startup recovery leaves skip and failure alone as
operator territory, and reaches ``abstraction_interrupted`` only at the next
process start. This module is that operator lever: a status-selected sweep that
re-dispatches abstraction per document and reports what happened to each one,
without waiting for a restart.

Safeguards:
- Dry-run is the default. The caller must pass ``apply=True`` for any dispatch,
  so a mistyped selector costs a worklist listing rather than provider spend.
- The status selector is validated against the pipeline-status vocabulary and an
  unrecognized token is named in the refusal alongside the accepted values.
- Enumeration opts out of the storage layer's default failed-pipeline exclusion.
  Without that opt-out the sweep would enumerate nothing and report a clean run.
- A per-document failure is recorded and the sweep continues. One unrecoverable
  document cannot strand the rest of the batch, which is the whole point of a
  bulk lever.
- ``limit`` caps a single run so a sweep larger than the execution window can be
  taken in chunks rather than killed part-way through with no record.
- Re-execution is selector-shaped: the worklist is recomputed from live pipeline
  status on every run, so a ``failed`` selector resumes an interrupted sweep
  (documents already recovered to ``abstraction_complete`` drop out) while
  ``all`` redoes every document that is not being processed at its turn.
  Platform-level retry tolerance for the sweep
  leans on this property; the destructive maintenance commands run with no
  retry at all (CAS-ADR-029).

Non-destructive: the sweep only regenerates abstracts on documents whose
projection chunks are still stored. It removes nothing.

This module is unreachable from the SAGE Core API and MCP server by
architectural invariant (import-topology test).
"""

from __future__ import annotations

import asyncio
import sys
from datetime import datetime, timezone

from sage.adapters.interfaces import GraphStore
from sage.models.enums import (
    TERMINAL_PIPELINE_STATUS_VALUES,
    PipelineStatus,
    ReabstractOutcome,
)
from sage.models.schemas import Document, ReabstractReport, ReabstractReportEntry

# Selector token expanding to the whole pipeline-status vocabulary.
ALL_SELECTOR = "all"

# Statuses swept when the caller supplies no selector: the terminal states a
# document reaches with its abstract missing. The remaining terminal state
# already has an abstract, and a non-terminal one is mid-flight and owned by the
# running worker.
#
# Some documents in these states have no stored chunks -- a failure during
# indexing, or work dropped before it reached that stage -- and the dispatch
# below refuses those, reporting the refusal per document. That is the intended
# behavior *here* and not in the deferred sweep, which enumerates
# `abstraction_skipped` only. The difference is the caller, not the dispatch:
# this is an attended operator tool whose contract is to report what happened to
# each document, run against a worklist the operator selected and reads; the
# deferred sweep is an unattended contract that an automated caller acts on. A
# refusal is a finding in the first and noise in the second.
DEFAULT_STATUSES: frozenset[str] = frozenset(
    {
        PipelineStatus.FAILED.value,
        PipelineStatus.ABSTRACTION_SKIPPED.value,
        PipelineStatus.ABSTRACTION_INTERRUPTED.value,
    }
)

# Rows fetched per enumeration query. The predicate is pushed into the indexed
# pipeline_status column and paged, rather than pulling the whole vault into
# memory and filtering in Python.
_PAGE_SIZE = 500

# Poll interval for the post-dispatch wait-for-terminal loop. Matches the
# in-process service path: each abstraction takes seconds, so 50 ms keeps the
# polling overhead negligible without adding perceptible latency.
_POLL_INTERVAL_SECONDS = 0.05

# How long one document may take to settle before the sweep reports it and moves
# on. Generous, because slow generation and its retries are legitimate. One
# worker abstracts every document, so one that stalls there holds the next as
# well, and the sweep ends after two such waits in a row. Both waits are shorter
# than the hosted job's own time limit, so a sweep that stalls early still
# reports. One that stalls late in a long run can be stopped by the platform
# first, leaving only the lines already printed for each document.
_WAIT_TIMEOUT_SECONDS = 1200.0

# Sentinel returned when a document does not settle within that time.
_WAIT_TIMEOUT = "timeout"

# Sentinel returned when a document disappears between dispatch and settling.
_MISSING = "missing"


def parse_status_selector(raw: str | None) -> frozenset[str]:
    """Resolve a status-selector string to a set of pipeline-status values.

    An empty or absent selector yields :data:`DEFAULT_STATUSES`. The token
    ``all`` expands to the full vocabulary, read off the enum so a status added
    later is covered rather than silently dropped; because it is a superset,
    mixing it with named statuses is honored rather than refused. Tokens are
    comma-separated, whitespace-tolerant, and case-insensitive.

    Raises:
        ValueError: an unrecognized token, named alongside the accepted values.
    """
    vocabulary = frozenset(s.value for s in PipelineStatus)
    text = (raw or "").strip()
    if not text:
        return DEFAULT_STATUSES
    tokens = [t.strip().lower() for t in text.split(",") if t.strip()]
    if not tokens:
        return DEFAULT_STATUSES
    if ALL_SELECTOR in tokens:
        return vocabulary
    unknown = [t for t in tokens if t not in vocabulary]
    if unknown:
        raise ValueError(
            f"unrecognized pipeline status {', '.join(repr(t) for t in unknown)}; "
            f"accepted values are {', '.join(sorted(vocabulary))} "
            f"(or {ALL_SELECTOR!r} for every status)."
        )
    return frozenset(tokens)


async def collect_worklist(
    *,
    graph_store: GraphStore,
    statuses: frozenset[str],
    limit: int | None,
) -> tuple[list[Document], int]:
    """Enumerate documents in the selected statuses, capped at ``limit``.

    Returns the (possibly capped) worklist and the total number of matching
    documents across every selected status, so the caller can report how much a
    cap left behind. Statuses are visited in the vocabulary's declaration order
    for a stable worklist.

    Every query opts out of the default failed-pipeline exclusion: ``failed`` is
    the status this sweep exists to recover, and the default would filter it out.

    Because enumeration reads live ``pipeline_status``, a re-run with a
    ``failed`` selector resumes — recovered documents no longer match — while
    ``all`` re-enumerates everything.
    """
    worklist: list[Document] = []
    total = 0
    for status in (s.value for s in PipelineStatus):
        if status not in statuses:
            continue
        offset = 0
        while True:
            remaining = None if limit is None else limit - len(worklist)
            page_size = _PAGE_SIZE if remaining is None else max(min(_PAGE_SIZE, remaining), 1)
            page, matched = await graph_store.query_documents(
                filters={"pipeline_status": status},
                limit=page_size,
                offset=offset,
                default_exclude_failed=False,
            )
            if offset == 0:
                # Counted once per status, before any cap short-circuits the
                # paging, so the total reflects the whole selection.
                total += matched
            if remaining is not None and remaining <= 0:
                break
            take = page if remaining is None else page[:remaining]
            worklist.extend(take)
            offset += len(page)
            if not page or offset >= matched:
                break
    return worklist, total


def consecutive_stalls(previous: int, status: str) -> int:
    """Reset the run of timeouts on any settled document."""
    return previous + 1 if status == _WAIT_TIMEOUT else 0


async def _wait_for_terminal(
    graph_store: GraphStore, ingestion_service, document_id: str, poll_interval: float
) -> str:
    """Poll a document's pipeline status until terminal, then return it.

    Returns :data:`_MISSING` when the document disappears mid-flight, and
    :data:`_WAIT_TIMEOUT` when it does not settle in time. The status is read
    before the deadline is checked, so a document that settled during the last
    interval is reported as what it became.
    """
    deadline = asyncio.get_running_loop().time() + _WAIT_TIMEOUT_SECONDS
    while True:
        doc = await graph_store.get_document(document_id)
        if doc is None:
            return _MISSING
        status = str(doc.pipeline_status)
        # An edit interrupts the document only until its job resumes it.
        resuming = status == PipelineStatus.ABSTRACTION_INTERRUPTED and (
            ingestion_service.is_processing(document_id)
        )
        if status in TERMINAL_PIPELINE_STATUS_VALUES and not resuming:
            return status
        if asyncio.get_running_loop().time() >= deadline:
            return _WAIT_TIMEOUT
        await asyncio.sleep(poll_interval)


async def run_sweep(
    *,
    graph_store: GraphStore,
    ingestion_service,
    vault_id: str,
    worklist: list[Document],
    reason: str | None = None,
    poll_interval: float = _POLL_INTERVAL_SECONDS,
) -> ReabstractReport:
    """Dispatch reabstraction for the documents in ``worklist`` and report.

    Each document is read again at its turn. One that is still being processed
    is reported with its status as a failed dispatch and left alone. An abstract
    another process starts between that read and the dispatch is still taken
    over; unfinished indexing is refused. The others are dispatched, then polled
    to a terminal status. A dispatch that raises and a document that settles
    anywhere other than ``abstraction_complete`` are both recorded as failures
    and the sweep continues to the next document. Two documents in a row that do
    not settle in time mean the worker itself has stalled: the sweep then ends,
    says how many documents it did not dispatch, and reports the rest.

    ``reason`` is recorded on each document as the decision to process it again,
    and opens one fresh abstract allowance for it. Without one, a document whose
    allowance is spent is reported as refused. A sweep dispatched again with the
    same reason opens nothing more for a document it already reached.

    ``skipped_pdf_count`` is always zero: a failed PDF is exactly as worth
    recovering as any other document, so this sweep applies no source-type
    filter. The field is carried to keep the report shape uniform with the
    deferred-abstract report. ``no_readable_text_count`` is always zero for
    the same reason: this sweep passes over none of the documents the operator
    selected without reporting why.
    """
    entries: list[ReabstractReportEntry] = []
    reabstracted = 0
    failed = 0
    total = len(worklist)
    timeouts_in_a_row = 0

    for index, doc in enumerate(worklist, start=1):
        started = datetime.now(timezone.utc)
        message = None
        try:
            current = await graph_store.get_document(doc.id)
            if (
                current is not None
                and str(current.pipeline_status) not in TERMINAL_PIPELINE_STATUS_VALUES
            ):
                message = f"still being processed ({current.pipeline_status})"
            else:
                await ingestion_service.reabstract(doc.id, reprocessing_decision=reason)
        except Exception as exc:
            message = f"dispatch failed: {exc!r}"
        if message is not None:
            elapsed = (datetime.now(timezone.utc) - started).total_seconds()
            entries.append(
                ReabstractReportEntry(
                    document_id=doc.id,
                    outcome=ReabstractOutcome.DISPATCH_FAILED,
                    error_message=message,
                    elapsed_seconds=elapsed,
                )
            )
            failed += 1
            print(f"[{index:5d}/{total}]  x  {doc.id}  {message}", flush=True)
            continue

        status = await _wait_for_terminal(graph_store, ingestion_service, doc.id, poll_interval)
        elapsed = (datetime.now(timezone.utc) - started).total_seconds()
        timeouts_in_a_row = consecutive_stalls(timeouts_in_a_row, status)
        if status == PipelineStatus.ABSTRACTION_COMPLETE.value:
            entries.append(
                ReabstractReportEntry(
                    document_id=doc.id,
                    outcome=ReabstractOutcome.SUCCESS,
                    elapsed_seconds=elapsed,
                )
            )
            reabstracted += 1
            print(f"[{index:5d}/{total}]  ok {doc.id}  {elapsed:6.1f}s", flush=True)
        elif status == _WAIT_TIMEOUT:
            message = (
                f"not settled after {_WAIT_TIMEOUT_SECONDS:.0f}s; the work may still be "
                "running. Read the document's pipeline_status before dispatching it again"
            )
            entries.append(
                ReabstractReportEntry(
                    document_id=doc.id,
                    outcome=ReabstractOutcome.TIMEOUT,
                    error_message=message,
                    elapsed_seconds=elapsed,
                )
            )
            failed += 1
            print(f"[{index:5d}/{total}]  x  {doc.id}  {message}", flush=True)
            if timeouts_in_a_row == 2 and index < total:
                print(
                    f"Stopping: two documents in a row did not settle, so the abstraction "
                    f"worker has stalled. {total - index} document(s) not dispatched.",
                    flush=True,
                )
                break
        elif status == PipelineStatus.ABSTRACTION_INTERRUPTED.value:
            # Named before the residual arm for the same reason the service
            # sweep names it: stopped or superseded work does not establish
            # a provider failure, so it is distinct from llm_failure.
            message = (
                "abstraction work was stopped or superseded before publication. "
                "No provider failure is inferred; inspect pipeline_error for the cause"
            )
            entries.append(
                ReabstractReportEntry(
                    document_id=doc.id,
                    outcome=ReabstractOutcome.INTERRUPTED,
                    error_message=message,
                    elapsed_seconds=elapsed,
                )
            )
            failed += 1
            print(f"[{index:5d}/{total}]  x  {doc.id}  {message}", flush=True)
        else:
            message = f"terminal pipeline_status: {status}"
            entries.append(
                ReabstractReportEntry(
                    document_id=doc.id,
                    outcome=ReabstractOutcome.LLM_FAILURE,
                    error_message=message,
                    elapsed_seconds=elapsed,
                )
            )
            failed += 1
            print(f"[{index:5d}/{total}]  x  {doc.id}  {message}", flush=True)

    return ReabstractReport(
        vault_id=vault_id,
        reabstracted_count=reabstracted,
        skipped_pdf_count=0,
        no_readable_text_count=0,
        failed_count=failed,
        entries=entries,
    )


async def reabstract_bulk(
    *,
    graph_store: GraphStore,
    ingestion_service,
    vault_id: str,
    statuses: frozenset[str],
    limit: int | None,
    reason: str | None,
    apply: bool,
    poll_interval: float = _POLL_INTERVAL_SECONDS,
) -> int:
    """Enumerate, report the plan, and (when ``apply``) run the sweep.

    Returns a process exit code: 0 for a dry run, an empty worklist, or a sweep
    in which every document reached ``abstraction_complete``; 1 when any
    document failed.
    """
    worklist, total = await collect_worklist(
        graph_store=graph_store, statuses=statuses, limit=limit
    )

    print(f"Vault:      {vault_id}")
    print(f"Statuses:   {', '.join(sorted(statuses))}")
    print(f"Reason:     {reason or '(none given; spent allowances stay closed)'}")
    print(f"Matching:   {total}")
    print(f"Worklist:   {len(worklist)}")
    if limit is not None and total > len(worklist):
        print(f"  capped at {limit}; {total - len(worklist)} document(s) left for a later run")
    print()

    if not worklist:
        print("(no documents in the selected statuses; nothing to do)")
        return 0

    if not apply:
        for doc in worklist:
            print(f"  {doc.id}  [{doc.pipeline_status}]  {doc.title}")
        print()
        print("(dry-run; set the apply flag to dispatch)")
        return 0

    report = await run_sweep(
        graph_store=graph_store,
        ingestion_service=ingestion_service,
        vault_id=vault_id,
        worklist=worklist,
        reason=reason,
        poll_interval=poll_interval,
    )

    print()
    print(
        f"reabstract complete: {report.reabstracted_count} succeeded, "
        f"{report.failed_count} failed, of {len(report.entries)} attempted."
    )
    if report.failed_count:
        print("Failures:", file=sys.stderr)
        for entry in report.entries:
            # Everything the count counts, listed. Keyed on "did not succeed"
            # rather than on the failure outcomes by name: naming them here
            # restates a set that goes stale the next time one is added -- as
            # it did when `interrupted` joined and this listing kept printing
            # a header over an empty set while the count above said one
            # failed. Safe as the complement of SUCCESS because this sweep
            # emits no skipped_pdf entries (skipped_pdf_count is always zero
            # here, for the reason the module docstring gives), so every
            # entry either succeeded or counted toward failed_count.
            if entry.outcome != ReabstractOutcome.SUCCESS:
                print(
                    f"  {entry.document_id}: [{entry.outcome.value}] {entry.error_message}",
                    file=sys.stderr,
                )
        return 1
    return 0

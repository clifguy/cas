"""Shared SSE delivery glue for batch ingestion.

Bridges the caller-neutral ``BatchIngestService`` pipeline to a
Server-Sent-Events byte stream. Both bulk-ingest delivery paths consume
this single generator so they emit byte-identical SSE: the in-process
``/app/ingest`` route (co-located profile) and the SAGE Core
upload+stream endpoint (hosted profile). Keeping the wire format in one
place makes cross-profile parity structural rather than merely tested.

This module yields ``data: <json>\\n\\n`` strings only; wrapping them
in a FastAPI ``StreamingResponse`` is the caller's job, so the service
layer stays free of HTTP-framework coupling.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import shutil
import tempfile
from collections.abc import AsyncGenerator, Callable
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any, BinaryIO

from pydantic import BaseModel

from sage.models.schemas import DocumentsCreated, ProgressEvent, SummaryEvent
from sage.models.wire import to_wire
from sage.services.batch_ingest import (
    BatchIngestService,
    FileDescriptor,
    IngestSummary,
    parsed_metadata_input,
)
from sage.services.source_io import run_source_work
from sage.services.streamed_run import Report, stream_run
from sage.services.transfer import staging_name

logger = logging.getLogger(__name__)

#: How much of an upload is in memory at once while it is copied to staging.
_COPY_BYTES = 1024 * 1024


@dataclass
class UploadedFile:
    """One uploaded file, open for reading, plus its caller-supplied descriptors.

    Neutral over the delivery transport: the FastAPI route hands over the file
    its ``UploadFile`` wraps, so the staging-and-stream service carries no
    framework coupling and no upload is read whole. Staging closes the file.
    """

    filename: str
    file: BinaryIO
    source_type: str | None
    parsed_metadata: dict[str, Any] | None = None
    tier3_metadata: dict[str, Any] | None = None
    sha256: str | None = None


def _sse_event(event: BaseModel) -> str:
    """Format an SSE ``data:`` line from a Pydantic event.

    Keys follow the published contract per field: an optional field is
    omitted when null (``document_id``/``error`` on progress events when
    not applicable, ``edge_warnings`` on summary events when empty), and a
    required one keeps its key whatever its value. The rule reaches the
    events nested in a summary as well as the summary itself.
    """
    return f"data: {json.dumps(to_wire(event), ensure_ascii=False)}\n\n"


def _summary_event_from(summary: IngestSummary) -> SummaryEvent:
    """Pure mapping from the pipeline's ``IngestSummary`` to the wire
    ``SummaryEvent``. Empty ``edge_warnings`` flattens to ``None`` so the
    optional field is dropped on serialization."""
    return SummaryEvent(
        event_type="summary",
        documents_created=DocumentsCreated(
            new=summary.docs_new,
            new_version=summary.docs_version,
        ),
        metadata_pending=summary.metadata_pending,
        edges_created=summary.edges_created,
        edges_staged=summary.edges_staged,
        edges_removed=summary.edges_removed,
        edges_dropped=summary.edges_dropped,
        abstracts_generated=summary.abstracts_generated,
        abstracts_deferred=summary.abstracts_deferred,
        error_count=summary.error_count,
        errors=summary.errors,
        pipeline_failures=summary.pipeline_failures,
        edge_warnings=summary.edge_warnings if summary.edge_warnings else None,
        dry_run=summary.dry_run,
        # Carried rather than flattened the way edge_warnings is: an
        # empty list on a dry run means every file was refused, which the
        # errors list accounts for, and is not the same as the field being
        # absent because no dry run happened.
        previews=summary.previews if summary.dry_run else None,
    )


async def batch_ingest_sse_stream(
    descriptors: list[FileDescriptor],
    vault_services: object,
    infer_edges: bool = True,
    needs_review: bool = True,
    dry_run: bool = False,
    agent: str | None = None,
    release: Callable[[], None] | None = None,
) -> AsyncGenerator[str, None]:
    """Run a batch ingest and yield its progress/summary events as SSE lines.

    The pipeline runs as a task the vault's services hold (``stream_run``), so
    progress streams to the client as each file lands. When the client goes
    away first the run is not cancelled: it is asked to stop, and finishes the
    file in progress, starting no other, and links the files it stored if
    ``infer_edges`` asks for links. The two ways a client is lost, by cancelling
    and by dropping the connection, look the same here. ``release`` is called
    once when the run ends, however it ends, for what the run reads and the
    response must not take away.

    A per-file failure does not end the stream -- it is collected into the
    summary's ``errors``. A failure of the batch itself does, and by
    propagating, which tears the caller's response down. The client sees a
    stream that ends without a ``summary`` event; the cause is logged, not
    sent.

    No error event is emitted, because by then the ``200`` is already
    committed -- both the staging loop and the pipeline run on this
    generator's first step. Every batch-ingest refusal that can be decided
    before the response opens is decided there, as a typed error envelope;
    what is left here cannot be, and the shape it takes matches the only
    other SSE stream in the service layer, whose exceptions propagate the
    same way.
    """
    stop = asyncio.Event()

    async def run(report: Report) -> None:
        async def on_file_start(index: int, total_files: int, filename: str) -> None:
            report(_progress_line(index, total_files, filename, "started"))

        async def on_file_done(
            index: int, total_files: int, filename: str, document_id: str | None
        ) -> None:
            report(
                _progress_line(index, total_files, filename, "completed", document_id=document_id)
            )

        async def on_file_error(index: int, total_files: int, filename: str, error: str) -> None:
            logger.error("Failed to ingest %s: %s", filename, error)
            report(_progress_line(index, total_files, filename, "failed", error=error))

        try:
            result = await BatchIngestService().run(
                files=descriptors,
                vault_services=vault_services,
                infer_edges=infer_edges,
                needs_review=needs_review,
                dry_run=dry_run,
                agent=agent,
                on_file_start=on_file_start,
                on_file_done=on_file_done,
                on_file_error=on_file_error,
                should_stop=stop.is_set,
            )
            report(_sse_event(_summary_event_from(result)))
        except Exception:
            # The stream carries no error payload, so the log is the only
            # place the cause survives; `exception` keeps the traceback.
            logger.exception("Batch ingest failed; ending the SSE stream")
            raise
        finally:
            if release is not None:
                release()

    async with contextlib.aclosing(
        stream_run(vault_services.streamed_runs, run, lambda _task: stop.set())
    ) as lines:
        async for line in lines:
            yield line


def _progress_line(
    index: int, total_files: int, filename: str, status: str, **outcome: str | None
) -> str:
    return _sse_event(
        ProgressEvent(
            event_type="progress",
            file_index=index,
            total_files=total_files,
            filename=filename,
            stage="projection",
            status=status,
            **outcome,
        )
    )


def _stage(received: BinaryIO, dest: Path) -> None:
    """Copy ``received`` to ``dest`` in pieces, and give the received copy up."""
    with received, dest.open("wb") as staged:
        shutil.copyfileobj(received, staged, _COPY_BYTES)


async def stream_uploaded_batch_ingest(
    uploads: list[UploadedFile],
    vault_services: object,
    infer_edges: bool = True,
    needs_review: bool = True,
    dry_run: bool = False,
    agent: str | None = None,
) -> AsyncGenerator[str, None]:
    """Stage uploaded file content and stream a batch ingest as SSE.

    The hosted-profile entry point: each upload's bytes are copied to a
    temporary directory under the SAGE process with the original filename
    preserved (so the vault's FilenameParser sees the right stem and
    provenance hashes the uploaded bytes), then ingested through the same
    ``batch_ingest_sse_stream`` the co-located profile drives -- so both
    profiles produce equivalent summaries. Each part is staged in its own
    subdirectory, named by its position in the batch: two uploads may share
    a filename, and staging them side by side under one directory would let
    the later one replace the earlier one's bytes before either is ingested.
    The separator is a directory rather than a change to the basename, so
    what the parser and the vault's retention see is still the upload's own
    name. A filename that reduces to no usable basename (``"."``, ``".."``,
    or nothing at all) is staged under a synthetic name, the same reduction
    the token leg applies, rather than resolving to the staging directory
    itself and failing mid-stream. The copies are made in pieces on a source
    thread, so the server answers other requests meanwhile, and the vault's
    services are held until the run, which takes a hold of its own, has begun.
    Each received file is closed once copied, so an upload is not on disk twice
    while its batch runs. A per-file failure names the file by the
    upload's own filename, not by the staging path it was written to. The
    run removes the staging directory when it ends, which may be after the
    response has: it reads each file only when it comes to it.

    Under ``dry_run`` the bytes are staged and evaluated exactly as they
    otherwise would be, and then discarded with the staging directory when
    the run ends: content arrives by upload rather than by path here, so
    the preview cannot spare the transfer, only the persistence. Retaining
    the staged copy for a later real call would mean holding a caller's
    bytes past the request that delivered them, which needs a handle to
    redeem them by and a lifetime to bound them with; a caller that wants
    the batch ingested uploads it again.
    """
    staging_dir = Path(tempfile.mkdtemp(prefix="sage-batch-ingest-"))
    try:
        descriptors: list[FileDescriptor] = []
        with vault_services.ingestion_service.hold_services():
            for index, upload in enumerate(uploads):
                declared = upload.filename or f"upload_{index}"
                safe_name = staging_name(declared, f"upload_{index}")
                part_dir = staging_dir / str(index)
                part_dir.mkdir()
                dest = part_dir / safe_name
                await run_source_work(partial(_stage, upload.file, dest))
                descriptors.append(
                    FileDescriptor(
                        file_path=str(dest),
                        source_type=upload.source_type,
                        parsed_metadata=parsed_metadata_input(upload.parsed_metadata, dest.stem),
                        # The staged path is where the bytes are; the upload's
                        # own name is what a refusal names back at the caller.
                        declared_source=declared,
                        server_staged=True,
                        tier3_metadata=upload.tier3_metadata,
                        sha256=upload.sha256,
                    )
                )
    except BaseException:
        shutil.rmtree(staging_dir, ignore_errors=True)
        raise
    # From here the run owns the staged bytes: it reads them for as long as it
    # lasts, which may be longer than the response. Nothing is awaited before its
    # first step, or the vault could be replaced between the two holds.
    async with contextlib.aclosing(
        batch_ingest_sse_stream(
            descriptors,
            vault_services,
            infer_edges=infer_edges,
            needs_review=needs_review,
            dry_run=dry_run,
            agent=agent,
            release=lambda: shutil.rmtree(staging_dir, ignore_errors=True),
        )
    ) as chunks:
        async for chunk in chunks:
            yield chunk

"""Unit tests for IngestStreamingService.

The streaming service owns the SSE delivery glue extracted from
``app.backend.router.ingest_endpoint``. These tests exercise:

  - Pre-stream validation: empty file lists must raise
    ``EmptyFileListError`` BEFORE ``StreamingResponse`` is constructed,
    so the client receives a 400 (not a started 200 stream).
  - Response shape: ``stream()`` returns a ``StreamingResponse`` with
    ``media_type == "text/event-stream"``.
  - Pure field mapping: ``_summary_event_from`` turns an
    ``IngestSummary`` into a ``SummaryEvent`` correctly.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from fastapi.responses import StreamingResponse
from pydantic import ValidationError

from app.backend.exceptions import EmptyFileListError
from app.backend.ingest_streaming_service import (
    IngestStreamingService,
    _summary_event_from,
)
from app.backend.models import (
    BatchIngestFileError,
    BatchPipelineFailure,
    EdgeWarning,
    IngestFileItem,
    IngestRequest,
    ParsedMetadata,
    ProgressEvent,
    SummaryEvent,
)
from sage.models.enums import SourceType
from sage.models.schemas import DocTypeRequirements, IngestPreview
from sage.models.wire import to_wire
from sage.services.batch_ingest import IngestSummary


def _stub_services() -> MagicMock:
    """Lightweight SAGEServices stub. ``stream()`` should never touch
    these for the empty-list case, and only references them once it
    constructs the StreamingResponse (the generator is lazy)."""
    return MagicMock()


class TestStreamValidation:
    def test_stream_raises_empty_file_list_for_empty_files(self) -> None:
        service = IngestStreamingService(vault_services=_stub_services())
        body = IngestRequest(vault_id="example_vault", files=[])
        with pytest.raises(EmptyFileListError):
            service.stream(body)


class TestStreamResponseShape:
    def test_stream_returns_streaming_response_with_sse_media_type(self) -> None:
        service = IngestStreamingService(vault_services=_stub_services())
        body = IngestRequest(
            vault_id="example_vault",
            files=[
                IngestFileItem(
                    file_path="/tmp/probe.md",
                    source_type="markdown",
                    parsed_metadata=ParsedMetadata(title="probe"),
                )
            ],
        )
        response = service.stream(body)
        assert isinstance(response, StreamingResponse)
        assert response.media_type == "text/event-stream"


class TestSummaryEventFrom:
    def test_summary_event_from_maps_ingest_summary_fields(self) -> None:
        summary = IngestSummary(
            docs_new=3,
            docs_version=1,
            metadata_pending=2,
            abstracts_generated=4,
            abstracts_deferred=0,
            edges_created={"supersedes": 2},
            edges_staged={"covers": 1},
            edges_removed=1,
            edges_dropped=0,
            edge_warnings=[],
            error_count=1,
            errors=[
                BatchIngestFileError(
                    file_index=0,
                    filename="bad.md",
                    source_path="/in/bad.md",
                    message="boom",
                )
            ],
            pipeline_failures=[
                BatchPipelineFailure(
                    file_index=1,
                    filename="down.md",
                    document_id="aaaaaaaa_down",
                    pipeline_error="off",
                )
            ],
        )
        event = _summary_event_from(summary)
        assert isinstance(event, SummaryEvent)
        assert event.event_type == "summary"
        assert event.documents_created.new == 3
        assert event.documents_created.new_version == 1
        assert event.metadata_pending == 2
        assert event.abstracts_generated == 4
        assert event.abstracts_deferred == 0
        assert event.edges_created == {"supersedes": 2}
        assert event.edges_staged == {"covers": 1}
        assert event.edges_removed == 1
        assert event.edges_dropped == 0
        assert event.error_count == 1
        assert [to_wire(e) for e in event.errors] == [
            {
                "file_index": 0,
                "filename": "bad.md",
                "source_path": "/in/bad.md",
                "message": "boom",
            }
        ]
        assert event.pipeline_failures == summary.pipeline_failures
        # Empty warnings list maps to None on the event, and the field is
        # declared optional, so the wire omits the key.
        assert event.edge_warnings is None

    def test_summary_event_from_passes_through_nonempty_edge_warnings(self) -> None:
        warning = {
            "source": "doc_v2",
            "target": "doc_v1",
            "edge_type": "supersedes",
            "reason": "supersede_target_not_transitionable",
            "detail": "Cannot supersede document doc_v1: observed state 'completed'",
        }
        summary = IngestSummary(edge_warnings=[EdgeWarning(**warning)])
        event = _summary_event_from(summary)
        assert event.edge_warnings is not None
        assert [entry.model_dump() for entry in event.edge_warnings] == [warning]

    def test_summary_event_serializes_edge_warnings_unchanged(self) -> None:
        """The wire payload preserves the producer's warning entries
        key-for-key and order-for-order, and drops unknown keys instead of
        raising — a producer that carries a key the wire shape does not
        declare must degrade, never break the stream. That matters more now
        than it did: a raise here no longer merely mis-serializes, it
        terminates the stream without a summary."""
        warning = {
            "source": "imports/new.md",
            "target": "imports/old.md",
            "edge_type": "supersedes",
            "reason": "ingestion_failed",
            "detail": "Target file failed ingestion: imports/old.md",
        }
        summary = IngestSummary(
            edges_dropped=1,
            edge_warnings=[EdgeWarning(**{**warning, "hint": "not part of the wire shape"})],
        )
        event = _summary_event_from(summary)
        payload = to_wire(event)
        assert payload["edge_warnings"] == [warning]
        assert list(payload["edge_warnings"][0]) == list(warning)

    def test_summary_event_rejects_warning_entry_missing_required_keys(self) -> None:
        """Every warning field is required: an entry that lacks the
        emitter's key set fails validation rather than reaching the wire
        half-shaped.

        Anti-coincidental-pass: an EdgeWarning whose fields carried
        defaults would pass the round-trip tests above unchanged; only a
        rejected under-shaped entry separates required fields from
        defaulted ones.

        These four tests are the only ones in this class that still hand
        ``IngestSummary`` a raw dict, and deliberately so. The shared
        builders now emit validated models, so no production path can put a
        half-shaped entry in front of this boundary -- but ``IngestSummary``
        is a plain dataclass whose annotation checks nothing at runtime, so a
        producer that appends to the collection directly instead of going
        through the builder still can. That bypass is what these guard, and a
        raw dict is the only way to express it.
        """
        summary = IngestSummary(
            edge_warnings=[{"edge_type": "supersedes", "warning": "skew"}],
        )
        with pytest.raises(ValidationError):
            _summary_event_from(summary)

    def test_summary_event_serializes_message_only_entry_without_code_or_detail(self) -> None:
        """A per-file failure that carried no typed error serializes with the
        filename, the caller's path, and the message -- and no ``code`` or
        ``detail`` key -- so a consumer sees the absence, not a null.

        Anti-coincidental-pass: equality on the wire payload. A model that
        emitted the optional fields as ``null`` would satisfy any per-key
        containment check while misreporting a typed detail that does not
        exist.
        """
        entry = {
            "file_index": 0,
            "filename": "bad.md",
            "source_path": "/in/bad.md",
            "message": "boom",
        }
        summary = IngestSummary(error_count=1, errors=[BatchIngestFileError(**entry)])
        payload = to_wire(_summary_event_from(summary))
        assert payload["errors"] == [entry]

    def test_summary_event_carries_code_and_detail_for_a_typed_entry(self) -> None:
        """A per-file failure that was a typed error serializes with its code
        and its detail dict intact, alongside the message-only fields.

        Anti-coincidental-pass: the ``detail`` value is a nested dict with a
        non-string leaf, so a model that flattened or stringified it would
        fail the equality.
        """
        entry = {
            "file_index": 3,
            "filename": "bad.md",
            "source_path": "/in/bad.md",
            "message": "refused",
            "code": "vault_source_path_refused",
            "detail": {"source_path": "/in/bad.md", "attempt": 2},
        }
        summary = IngestSummary(error_count=1, errors=[BatchIngestFileError(**entry)])
        payload = to_wire(_summary_event_from(summary))
        assert payload["errors"] == [entry]

    def test_summary_event_rejects_error_entry_missing_message(self) -> None:
        """The message-only fields are required: an entry that lacks its
        ``message`` fails validation rather than reaching the wire
        half-shaped.

        Anti-coincidental-pass: an ``errors`` field typed as a list of
        untyped dicts passes every round-trip test above unchanged; only a
        rejected under-shaped entry proves the entry is a typed model, and
        the error must name ``message`` so a rejection for some other
        reason cannot stand in.

        These four tests are the only ones in this class that still hand
        ``IngestSummary`` a raw dict, and deliberately so. The shared
        builders now emit validated models, so no production path can put a
        half-shaped entry in front of this boundary -- but ``IngestSummary``
        is a plain dataclass whose annotation checks nothing at runtime, so a
        producer that appends to the collection directly instead of going
        through the builder still can. That bypass is what these guard, and a
        raw dict is the only way to express it.
        """
        summary = IngestSummary(
            error_count=1,
            errors=[{"file_index": 0, "filename": "bad.md", "source_path": "/in/bad.md"}],
        )
        with pytest.raises(ValidationError) as excinfo:
            _summary_event_from(summary)
        assert "message" in str(excinfo.value)

    def test_summary_event_rejects_error_entry_missing_file_index(self) -> None:
        """The file's position in the batch is required on every entry: an
        entry that lacks ``file_index`` fails validation rather than reaching
        the wire without the one field that separates two same-named files.

        Anti-coincidental-pass: an optional ``file_index`` would accept this
        entry and serialize it without the key; only a rejection proves the
        field is required, and the error must name it.

        These four tests are the only ones in this class that still hand
        ``IngestSummary`` a raw dict, and deliberately so. The shared
        builders now emit validated models, so no production path can put a
        half-shaped entry in front of this boundary -- but ``IngestSummary``
        is a plain dataclass whose annotation checks nothing at runtime, so a
        producer that appends to the collection directly instead of going
        through the builder still can. That bypass is what these guard, and a
        raw dict is the only way to express it.
        """
        summary = IngestSummary(
            error_count=1,
            errors=[{"filename": "bad.md", "source_path": "/in/bad.md", "message": "boom"}],
        )
        with pytest.raises(ValidationError) as excinfo:
            _summary_event_from(summary)
        assert "file_index" in str(excinfo.value)

    def test_summary_event_rejects_negative_file_index(self) -> None:
        """``file_index`` is a zero-based position: a negative value fails
        validation.

        Anti-coincidental-pass: a bare ``int`` field accepts ``-1``; only the
        lower bound rejects it. A bound set one too high (``ge=1``) also
        rejects ``-1`` and would pass this test alone; it is excluded by the
        round-trip tests in this class, whose entries all carry
        ``file_index: 0`` on the success path, so the discriminating
        evidence is that pair rather than this rejection by itself.

        These four tests are the only ones in this class that still hand
        ``IngestSummary`` a raw dict, and deliberately so. The shared
        builders now emit validated models, so no production path can put a
        half-shaped entry in front of this boundary -- but ``IngestSummary``
        is a plain dataclass whose annotation checks nothing at runtime, so a
        producer that appends to the collection directly instead of going
        through the builder still can. That bypass is what these guard, and a
        raw dict is the only way to express it.
        """
        summary = IngestSummary(
            error_count=1,
            errors=[
                {
                    "file_index": -1,
                    "filename": "bad.md",
                    "source_path": "/in/bad.md",
                    "message": "boom",
                }
            ],
        )
        with pytest.raises(ValidationError):
            _summary_event_from(summary)


class TestProgressEventShape:
    def test_progress_event_rejects_negative_file_index(self) -> None:
        """``ProgressEvent.file_index`` is the same zero-based position the
        summary's error entries carry, and is bounded the same way: a
        negative value fails validation while zero constructs.

        Anti-coincidental-pass: a bare ``int`` accepts ``-1``; a bound set
        one too high rejects the zero the success-path half constructs, so
        the pair excludes both.
        """
        fields = {
            "event_type": "progress",
            "total_files": 1,
            "filename": "a.md",
            "stage": "projection",
            "status": "started",
        }
        assert ProgressEvent(file_index=0, **fields).file_index == 0
        with pytest.raises(ValidationError):
            ProgressEvent(file_index=-1, **fields)


class TestDryRunReachesThePipeline:
    """The flag the request body declares must reach the batch service.

    `IngestRequest.dry_run` promises that nothing is persisted. A path
    that accepts the field and drops it does the opposite of what it
    declares, which is the worst shape a no-op can take -- the caller
    reads a summary and believes a preview happened. These tests hold
    the two links in that chain: the streaming service forwarding the
    flag, and the summary mapping carrying the result back.
    """

    def test_stream_forwards_dry_run_to_the_sse_generator(self, monkeypatch) -> None:
        """Anti-coincidental-pass: the paired real-run case below asserts
        the same argument is False when the body does not set it, so an
        implementation hard-coding either value fails one of the pair.
        Asserting only that the parameter is *present* would pass against
        a hard-coded True, which persists nothing but also previews a
        batch the caller asked to land.
        """
        seen: dict[str, object] = {}

        def _capture(descriptors, vault_services, **kwargs):
            seen.update(kwargs)
            return iter(())

        monkeypatch.setattr(
            "app.backend.ingest_streaming_service.batch_ingest_sse_stream", _capture
        )
        service = IngestStreamingService(vault_services=_stub_services())
        service.stream(
            IngestRequest(
                vault_id="example_vault",
                files=[IngestFileItem(file_path="/tmp/probe.md", source_type="markdown")],
                dry_run=True,
            )
        )
        assert seen.get("dry_run") is True

    def test_stream_forwards_a_real_run_as_such(self, monkeypatch) -> None:
        """Negative control for the test above."""
        seen: dict[str, object] = {}

        def _capture(descriptors, vault_services, **kwargs):
            seen.update(kwargs)
            return iter(())

        monkeypatch.setattr(
            "app.backend.ingest_streaming_service.batch_ingest_sse_stream", _capture
        )
        service = IngestStreamingService(vault_services=_stub_services())
        service.stream(
            IngestRequest(
                vault_id="example_vault",
                files=[IngestFileItem(file_path="/tmp/probe.md", source_type="markdown")],
            )
        )
        assert seen.get("dry_run") is False

    @pytest.mark.parametrize(
        ("body_kwargs", "expected"),
        [
            pytest.param({"needs_review": False}, False, id="caller-authoritative"),
            pytest.param({}, True, id="default-queued"),
        ],
    )
    def test_stream_forwards_needs_review_to_the_sse_generator(
        self, monkeypatch, body_kwargs, expected
    ) -> None:
        """Anti-coincidental-pass: the paired default case asserts True, so an
        implementation hard-coding either value -- including the hard-code this
        change removes -- fails one arm of the pair. Asserting only that the
        parameter is present would pass against a hard-coded True.
        """
        seen: dict[str, object] = {}

        def _capture(descriptors, vault_services, **kwargs):
            seen.update(kwargs)
            return iter(())

        monkeypatch.setattr(
            "app.backend.ingest_streaming_service.batch_ingest_sse_stream", _capture
        )
        service = IngestStreamingService(vault_services=_stub_services())
        service.stream(
            IngestRequest(
                vault_id="example_vault",
                files=[IngestFileItem(file_path="/tmp/probe.md", source_type="markdown")],
                **body_kwargs,
            )
        )
        assert seen.get("needs_review") is expected

    def test_stream_carries_per_file_tier3_and_tags_onto_each_descriptor(self, monkeypatch) -> None:
        """Each file item's Tier-3 payload and tags reach that file's descriptor.

        Anti-coincidental-pass: the two items carry different payloads and both
        descriptors are read, so a defect that smeared one across the batch, or
        let the last one win, fails. The probe tag contains a comma, which the
        ``codes`` join-and-resplit route would split into two.
        """
        seen: list = []

        def _capture(descriptors, vault_services, **kwargs):
            seen.extend(descriptors)
            return iter(())

        monkeypatch.setattr(
            "app.backend.ingest_streaming_service.batch_ingest_sse_stream", _capture
        )
        service = IngestStreamingService(vault_services=_stub_services())
        service.stream(
            IngestRequest(
                vault_id="example_vault",
                files=[
                    IngestFileItem(
                        file_path="/tmp/one.md",
                        source_type="markdown",
                        parsed_metadata=ParsedMetadata(title="One", tags=["alpha,beta", "gamma"]),
                        tier3_metadata={"ticket_id": "T-0001"},
                    ),
                    IngestFileItem(
                        file_path="/tmp/two.md",
                        source_type="markdown",
                        parsed_metadata=ParsedMetadata(title="Two"),
                        tier3_metadata={"ticket_id": "T-0002"},
                    ),
                ],
            )
        )

        assert [d.tier3_metadata for d in seen] == [
            {"ticket_id": "T-0001"},
            {"ticket_id": "T-0002"},
        ]
        assert seen[0].parsed_metadata.tags == ["alpha,beta", "gamma"]
        assert seen[1].parsed_metadata.tags == []

    def test_stream_refuses_codes_and_tags_together_before_the_generator(self, monkeypatch) -> None:
        """An item supplying both is refused where the sibling surfaces refuse it.

        Anti-coincidental-pass: the conflict sits on the second item and the
        capture list must stay empty, so a check placed inside the generator --
        which would raise the same error -- fails. The expected location is
        computed by the MCP tool's own check rather than written by hand.
        """
        from sage.api.errors import InvalidParameterError
        from sage.app_tools import _parsed_metadata_of, _refuse_codes_and_tags_together

        with pytest.raises(InvalidParameterError) as expected:
            _refuse_codes_and_tags_together(
                _parsed_metadata_of(
                    [
                        {"file_path": "/tmp/one.md"},
                        {
                            "file_path": "/tmp/two.md",
                            "parsed_metadata": {"codes": ["PV06"], "tags": ["alpha"]},
                        },
                    ]
                )
            )

        seen: list = []

        def _capture(descriptors, vault_services, **kwargs):
            seen.extend(descriptors)
            return iter(())

        monkeypatch.setattr(
            "app.backend.ingest_streaming_service.batch_ingest_sse_stream", _capture
        )
        service = IngestStreamingService(vault_services=_stub_services())
        with pytest.raises(InvalidParameterError) as actual:
            service.stream(
                IngestRequest(
                    vault_id="example_vault",
                    files=[
                        IngestFileItem(file_path="/tmp/one.md", source_type="markdown"),
                        IngestFileItem(
                            file_path="/tmp/two.md",
                            source_type="markdown",
                            parsed_metadata=ParsedMetadata(
                                title="Two", codes=["PV06"], tags=["alpha"]
                            ),
                        ),
                    ],
                )
            )

        assert seen == []
        assert actual.value.detail == expected.value.detail

    def test_summary_event_carries_the_dry_run_echo_and_previews(self) -> None:
        """The wire event must report what the batch actually did.

        Both fields are declared on `SummaryEvent` and in both specs as
        present on a dry run. A mapping that omits them leaves a producer
        declared with no producer: the caller sees `dry_run: false` on a
        run that persisted nothing.
        """
        preview = IngestPreview(
            dry_run=True,
            would_create=True,
            resolved_doc_type="misc",
            resolved_source_type=SourceType.MARKDOWN,
            source_content_hash=None,
            duplicate_of=None,
            predecessor_id=None,
            would_supersede=False,
            tier3_validated=False,
            requirements=DocTypeRequirements(
                doc_type="misc",
                is_declared=True,
                has_metadata_schema=False,
                declared_tier3_fields=[],
                required_tier3_fields=[],
                unique_tier3_fields=[],
                permitted_source_types=None,
            ),
        )
        event = _summary_event_from(IngestSummary(dry_run=True, previews=[preview]))
        assert event.dry_run is True
        assert event.previews is not None
        assert [p.resolved_doc_type for p in event.previews] == ["misc"]

    def test_summary_event_reports_a_real_run_with_no_previews(self) -> None:
        """Negative control. A mapping that hard-coded either field passes
        one of this pair and fails the other."""
        event = _summary_event_from(IngestSummary())
        assert event.dry_run is False
        assert event.previews is None

    def test_summary_event_carries_an_empty_previews_list_on_a_dry_run(self) -> None:
        """A dry run in which every file was refused maps to an empty list,
        not to absent.

        The pair above uses a populated list, so a mapping written as
        ``summary.previews or None`` passes both halves of it while
        dropping the field on exactly the run this asserts. The wire
        contract says the field is present on a dry run, and the errors
        list is what accounts for such a batch.
        """
        event = _summary_event_from(IngestSummary(dry_run=True, previews=[]))
        assert event.dry_run is True
        assert event.previews == []


class TestSSEEncoding:
    """The SSE line carries its payload as UTF-8, not as escape sequences."""

    def test_sse_line_carries_non_ascii_characters_literally(self) -> None:
        """A non-ASCII filename reaches the wire as itself.

        Both SSE helpers build the line with ``json.dumps``, whose
        ``ensure_ascii`` default rewrites every non-ASCII character as a
        ``\\uXXXX`` escape -- a change no JSON client can observe, since both
        forms parse to the same string, and therefore one no assertion about
        parsed values can catch. It is still a wire-byte change, and it
        inflates a non-Latin filename several-fold.

        Asserted on the raw line rather than on the parsed payload for that
        reason: parsing is exactly the step that makes the two
        indistinguishable.
        """
        from sage.services.batch_ingest_stream import _sse_event

        filename = "réanalyse-文書.md"
        event = ProgressEvent(
            event_type="progress",
            file_index=0,
            total_files=1,
            filename=filename,
            stage="projection",
            status="started",
        )

        line = _sse_event(event)

        assert filename in line, (
            f"the SSE line escaped its non-ASCII characters instead of emitting them: {line!r}"
        )
        assert "\\u" not in line

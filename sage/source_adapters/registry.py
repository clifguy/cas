"""The process-wide source-adapter registry."""

from functools import cache

from sage.models.enums import MEDIA_SOURCE_TYPES, SourceType
from sage.source_adapters.audio_video_adapter import AudioAdapter, VideoAdapter
from sage.source_adapters.base import SourceAdapter
from sage.source_adapters.docx_adapter import DocxAdapter
from sage.source_adapters.image_adapter import ImageAdapter
from sage.source_adapters.markdown_adapter import MarkdownAdapter
from sage.source_adapters.pdf_adapter import PdfAdapter
from sage.source_adapters.pptx_adapter import PptxAdapter
from sage.source_adapters.structured_data_adapter import StructuredDataAdapter
from sage.source_adapters.xlsx_adapter import XlsxAdapter


def build_source_adapter_registry() -> dict[SourceType, SourceAdapter]:
    """Build the process-wide source-adapter registry.

    Adapter selection during ingestion resolves against this mapping, so a
    source type absent here raises ``adapter_not_found``. Vault
    configuration declares no adapters at all (CAS-ADR-046); availability
    is process-wide capability fixed by the installed implementations.
    """
    return {
        SourceType.MARKDOWN: MarkdownAdapter(),
        SourceType.DOCX: DocxAdapter(),
        SourceType.XLSX: XlsxAdapter(),
        SourceType.PDF: PdfAdapter(),
        SourceType.PPTX: PptxAdapter(),
        SourceType.STRUCTURED_DATA: StructuredDataAdapter(),
        SourceType.IMAGE: ImageAdapter(),
        SourceType.AUDIO: AudioAdapter(),
        SourceType.VIDEO: VideoAdapter(),
    }


@cache
def openable_source_extensions() -> frozenset[str]:
    """The registered extensions the host OS opener may be handed, lowercased.

    Every extension a non-media source adapter reads. Ingest does not limit
    stored sources to the registered extensions, since an explicit
    ``source_type`` outranks the extension, so the opener checks a stored path
    against this set itself. A media adapter's extensions are left out:
    registering a recording format for ingest is not a decision to launch the
    host's default viewer on agent request.
    """
    return frozenset(
        extension.lower()
        for source_type, adapter in build_source_adapter_registry().items()
        if source_type not in MEDIA_SOURCE_TYPES
        for extension in adapter.EXTENSIONS
    )

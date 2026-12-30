"""Base class and data structures for source adapters.

A source adapter reads a native file format and produces a structured
projection (text with heading hierarchy) suitable for indexing.
"""

import errno
import io
import re
import zipfile
from abc import ABC, abstractmethod
from collections.abc import Iterable
from copy import deepcopy
from dataclasses import dataclass, field
from itertools import accumulate
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from sage.models.discovery import EvidencePackage, SelectionConfig
    from sage.models.schemas import MediaProperties
    from sage.source_adapters.structure import FactLimits, FactStream

# Filename-derived tier3 extraction for ADR sources. The cas vault names
# ADR sources ``cas-adr-NNN_<title>.<ext>`` (lowercase prefix, exactly
# three digits, required title segment) across every source type that
# ADRs may use. Source adapters call :func:`extract_adr_id_from_filename`
# from their ``project`` methods so the resulting ``adr_id`` surfaces
# through ``ProjectionResult.metadata["adapter_tier3_metadata"]`` for the
# ingestion service to validate against the resolved doc_type's
# ``metadata_schema``.
_ADR_FILENAME_RE = re.compile(r"^cas-adr-(\d{3})_")


def extract_adr_id_from_filename(stem: str) -> dict | None:
    """Return ``{"adr_id": "NNN"}`` for a ``cas-adr-NNN_*`` filename stem.

    Returns ``None`` when the stem does not match the cas vault's ADR
    filename convention. Called from source-adapter ``project`` methods
    to populate ``ProjectionResult.metadata["adapter_tier3_metadata"]``.
    """
    match = _ADR_FILENAME_RE.match(stem)
    return {"adr_id": match.group(1)} if match is not None else None


def respell_created_path(text: str, created: Path | str, given: Path | str) -> str:
    """Return ``text`` with a path the adapter created respelled as the one it was given.

    A caller-facing message must name only the file the caller supplied. An
    adapter that writes a scratch file -- an OCR output, a content-type-rewritten
    shadow copy -- and hands it to its library gets back a diagnosis naming that
    scratch file: a location the caller never sent, which no longer exists by the
    time they read it, and whose absolute form discloses the process's temp layout
    under a hosted profile.

    The substitution belongs here, on the adapter side of the projection seam.
    The seam substitutes the path it passed in, so it structurally cannot reach a
    path created inside the adapter; the adapter is the only place that knows the
    scratch path at all.

    A substitution rather than a replacement: the library's own explanation of
    what went wrong is the part worth keeping, and only the location may change.
    A message that does not name the created path is returned unchanged.
    """
    return text.replace(str(created), str(given))


TEMP_LOCATION_MARKER = "<temporary location>"


def redact_temp_base(text: str, base: Path | str, given: Path | str) -> str:
    """Return ``text`` with a scratch *directory* replaced by a fixed marker.

    For files an adapter does not create but whose location it chooses: a tool
    the adapter invokes builds its own intermediates under a directory the
    adapter selected, and names one when it fails. Those files correspond to no
    path the caller supplied, so there is nothing to respell them as -- and
    substituting the caller's file for the directory would manufacture a path
    that looks real and names a file that never existed. A marker discloses
    nothing and fabricates nothing, while the tool's account of what went wrong
    survives around it.

    Every occurrence of ``given`` is held out of the redaction rather than the
    redaction being skipped when the two overlap. The caller's own file may sit
    under the scratch directory -- bytes staged into the temp area do exactly
    that -- and a blunt replacement would then eat the leading part of the very
    spelling this exists to protect. Skipping instead would leave the tool's
    intermediates disclosed whenever that happened. Splitting on ``given``
    reaches both: the caller's path survives byte-for-byte, everything around it
    is redacted.

    The base is matched in both its literal and its resolved spelling, since a
    tool reports whichever form it was given and a temp directory commonly
    reaches one through a symlink.
    """
    if not text:
        return text
    spellings = {str(base)}
    try:
        spellings.add(str(Path(base).resolve()))
    except OSError:
        pass

    def redact(segment: str) -> str:
        for spelling in sorted(spellings, key=len, reverse=True):
            if spelling:
                segment = segment.replace(spelling, TEMP_LOCATION_MARKER)
        return segment

    given_str = str(given)
    if not given_str:
        return redact(text)
    return given_str.join(redact(part) for part in text.split(given_str))


class SourceReadError(ValueError):
    """A source the adapter cannot read: malformed, truncated, encrypted, or not
    in the format the adapter projects.

    The caller's to correct, and so reported to it as such, where any other
    failure an adapter raises -- a missing processing dependency, a defect --
    stays a server fault. Raised with a single message naming the source, so the
    projection seam can respell its path. Adapters sit below the API layer and may
    not import its error hierarchy, so the translation to a public error happens at
    the service. A ``ValueError`` subclass, so nothing catching that type changes.
    """


#: The file errors that say the named source is missing, is a directory, may not
#: be read, or has a path no file can have.
UNREADABLE_SOURCE_ERRNOS: frozenset[int] = frozenset(
    {
        errno.ENOENT,
        errno.ENOTDIR,
        errno.EISDIR,
        errno.EACCES,
        errno.EPERM,
        errno.ELOOP,
        errno.ENAMETOOLONG,
    }
)


def is_disk_fault(exc: BaseException) -> bool:
    """Whether a failed read is the system's error rather than the source's.

    An error from the system carries its number; a library's own ``OSError``
    about malformed content does not. Some numbers are the source's all the
    same: those in :data:`UNREADABLE_SOURCE_ERRNOS`, and ``EINVAL``, which
    answers a seek to a position the file itself gave.

    The error may stand behind another. The package check reports it as the cause
    of a plain ``ValueError``. The standard library answers a failed read of a
    package's directory with ``BadZipFile``, and leaves it only as the context.
    """
    behind = exc.__context__ if isinstance(exc, zipfile.BadZipFile) else exc.__cause__
    return any(
        isinstance(error, OSError)
        and error.errno not in (None, errno.EINVAL)
        and error.errno not in UNREADABLE_SOURCE_ERRNOS
        for error in (exc, behind)
    )


class AdapterConfigError(ValueError):
    """A config value the adapter cannot use, refused before the source is read.

    Distinct from the ``ValueError`` an adapter raises for a source it cannot
    read: this one is the caller's to correct, and it carries the offending key
    and value so the request surfaces can report them without parsing the
    message. Adapters sit below the API layer and may not import its error
    hierarchy, so the translation to a public error happens at the service.
    """

    def __init__(self, key: str, value: object, expected: str) -> None:
        super().__init__(f"adapter config {key}={value!r}: {expected}")
        self.key = key
        self.value = value
        self.expected = expected


def _is_positive_int(value: object) -> bool:
    # ``bool`` is an ``int`` subclass; ``True`` is not a count.
    return isinstance(value, int) and not isinstance(value, bool) and value >= 1


def positive_int(config: dict | None, key: str, default: int) -> int:
    """``config[key]`` when it is an integer of at least 1, ``default`` when absent.

    Raises:
        AdapterConfigError: the key is present with any other value.
    """
    if not config or key not in config:
        return default
    value = config[key]
    if not _is_positive_int(value):
        raise AdapterConfigError(key, value, "expected an integer of at least 1")
    return value


def optional_positive_int(config: dict | None, key: str) -> int | None:
    """``config[key]`` when it is an integer of at least 1 or null, ``None`` when absent.

    Raises:
        AdapterConfigError: the key is present with any other value.
    """
    if not config or config.get(key) is None:
        return None
    value = config[key]
    if not _is_positive_int(value):
        raise AdapterConfigError(key, value, "expected an integer of at least 1, or null")
    return value


@dataclass
class HeadingNode:
    """A heading in the document's structural hierarchy."""

    level: int
    text: str
    path: str  # e.g., "Section 3 > Definitions > Normalization"
    content: str  # Text content under this heading
    # Offsets in ``content`` at which a paragraph starts, from an adapter whose
    # format says so (see ``paragraph_starts``). A blank line needs no offset.
    paragraph_starts: tuple[int, ...] = ()


def paragraph_starts(paragraphs: Iterable[str], shift: int = 0) -> tuple[int, ...]:
    """Where each of ``paragraphs`` starts once they are joined by line ends.

    ``shift`` is added to every offset, for text put before the paragraphs or,
    as a negative number, removed from their front.
    """
    ends = accumulate((len(paragraph) + 1 for paragraph in paragraphs), initial=shift)
    return tuple(offset for offset in ends if offset > 0)


@dataclass(frozen=True)
class ProjectedPassage:
    """Display text and authored evidence for one stable source slice."""

    heading_path: str
    content: str
    keyword_content: str
    section_index: int


@dataclass
class ProjectionResult:
    """Output of a source adapter's projection stage.

    The ``metadata`` dict is a free-form channel from adapter to ingestion.
    A few keys have reserved semantics:

    - ``source_modified_at`` (ISO 8601 string): file mtime, surfaced to
      the document's ``source_modified_at`` column.
    - ``adapter_tags`` (list[str]): tag strings the adapter contributes
      to ``document.tags``. Merged (union, deduplicated) with caller- and
      filename-contributed tags.
    - ``adapter_tag_prefixes`` (list[str]): namespace prefixes owned by
      the adapter. On re-ingest, existing tags matching these prefixes
      are stripped before the fresh ``adapter_tags`` are applied, so a
      stale adapter-emitted tag does not persist when the adapter would
      no longer emit it.
    - ``adapter_tier3_metadata`` (dict): tier3 fields the adapter
      contributes from source inspection (typically filename-driven).
      The ingestion service merges this below caller-supplied
      ``tier3_metadata`` (caller wins) per CAS-ADR-021. Validated
      against the resolved doc_type's ``metadata_schema`` before the
      document is persisted. On a forced re-ingest they fill only the
      fields the document lacks, and are left out when the result would
      not fit the type.

    ``preamble`` is the authored text that precedes the first heading and so
    belongs to no ``HeadingNode``. It is empty when the document opens at a
    heading, and when the document has no headings at all, since ``text`` is
    then the document's one passage.

    ``paragraph_starts`` holds the offsets at which a paragraph starts in
    ``preamble``, or in ``text`` when there are no headings.
    """

    text: str  # Full structured text
    headings: list[HeadingNode]  # Heading hierarchy
    content_hash: str  # SHA-256 of source file bytes
    adapter_version: str  # Adapter version string
    title: str  # Extracted document title
    metadata: dict = field(default_factory=dict)  # Extracted metadata
    preamble: str = ""  # Text before the first heading
    discovery_evidence: "EvidencePackage | None" = None
    # None preserves the historical adapter contract. Only an adapter which
    # inspected the complete supported cell surface may assert completeness.
    projection_complete: bool | None = None
    projection_limitations: tuple[str, ...] = ()
    passages: list[ProjectedPassage] | None = None
    # Intrinsic properties of a media recording (CAS-ADR-061), system-populated
    # on the document record. None for every other source.
    media_properties: "MediaProperties | None" = None
    # False when the source has no text dimensions at all: a recording whose
    # only derived facts are its intrinsic properties (CAS-ADR-061). Ingestion
    # then records projection, keyword indexing and passage embeddings as not
    # applicable rather than complete with zero passages.
    text_bearing: bool = True
    # Whether each paragraph is stored as a passage of its own. Set by ingestion
    # from the document's type, never by an adapter, and never for a projection
    # that supplies its own ``passages``.
    split_paragraphs: bool = False
    paragraph_starts: tuple[int, ...] = ()


def discovery_configuration(config: dict | None) -> tuple["SelectionConfig", "FactLimits"]:
    """Validate reserved live settings through their single policy authorities."""
    from sage.models.discovery import SelectionConfig, check_configuration_tree
    from sage.source_adapters.structure import FactLimits

    try:
        check_configuration_tree(config if config is not None else {})
    except (TypeError, ValueError) as exc:
        raise AdapterConfigError(
            "discovery_configuration",
            "<configuration omitted: exceeds representation bounds>",
            str(exc),
        ) from exc
    resolved = []
    for key, constructor in (
        ("discovery_selection", SelectionConfig),
        ("discovery_facts", FactLimits),
    ):
        value = (config or {}).get(key, {})
        if not isinstance(value, dict):
            raise AdapterConfigError(key, value, "expected a configuration mapping")
        try:
            resolved.append(constructor(**value))
        except (TypeError, ValueError) as exc:
            raise AdapterConfigError(key, value, str(exc)) from exc
    return resolved[0], resolved[1]


class SourceAdapter(ABC):
    """Abstract base for source file adapters."""

    NATIVE_FACTS = False
    VERSION: str = "0.0.0"
    EXTENSIONS: list[str] = []

    def check_config(self, config: dict | None) -> None:
        """Refuse a config value this adapter cannot use, without reading any source.

        Lets a caller refuse a request before acting on its source -- an ingest
        retains the bytes before projecting them. ``project`` refuses the same
        values, so an adapter overriding one keeps the other in step; an adapter
        whose config needs no checking leaves both alone.

        Raises:
            AdapterConfigError: a value in ``config`` the adapter cannot use.
        """

        discovery_configuration(config)

    def effective_config(self, config: dict | None) -> dict:
        """Resolve the actual projection settings for an immutable attempt snapshot."""
        self.check_config(config)
        return deepcopy(config or {})

    def discover_facts(
        self,
        source_path: Path,
        projection: ProjectionResult | None = None,
        limits: "FactLimits | None" = None,
        *,
        narrative_input_bytes: int | None = None,
    ) -> "FactStream":
        """Expose bounded native facts independently of the readable projection.

        Shared discovery policy selects evidence; this method neither changes
        projection nor invokes an inference provider. Narrative formats require
        their already established projection. Iteration owns resource closure.
        """
        from sage.source_adapters.structure import FactLimits, source_facts

        return source_facts(
            source_path,
            projection,
            limits or FactLimits(),
            native=self.NATIVE_FACTS,
            narrative_input_bytes=narrative_input_bytes,
        )

    @abstractmethod
    async def project(self, source_path: Path, config: dict | None = None) -> ProjectionResult:
        """Read source file and produce structured projection."""


# Fixed decompression limits for zip-packaged sources (docx, pptx, xlsx),
# checked against the archive's directory before any parser inflates a member:
# the total uncompressed size, the member count, and the ratio of a large
# member's uncompressed to compressed size. Each sits well above what an
# ordinary office document reaches.
_MAX_PACKAGE_UNCOMPRESSED_BYTES = 256 * 1024 * 1024
_MAX_PACKAGE_MEMBERS = 10_000
_MAX_MEMBER_RATIO = 100
_RATIO_CHECKED_FROM_BYTES = 1024 * 1024


class SourceBytes(io.BytesIO):
    """A source read whole, for a library to open without going back to the disk.

    A library that opens a file itself can report a failed read as a bad file, or
    leave out what it did not read. Text made from this object gives the file's
    path, which the libraries put in their messages.
    """

    def __init__(self, raw: bytes, path: Path) -> None:
        super().__init__(raw)
        self._path = path

    def __str__(self) -> str:
        return str(self._path)

    def __repr__(self) -> str:
        return repr(str(self._path))


def check_zip_package(path: "Path | SourceBytes") -> None:
    """Refuse a zip package whose declared sizes exceed the decompression limits.

    Reads only the archive's central directory, so the check costs nothing in
    proportion to what the members would inflate to. Raises
    :class:`SourceReadError` for a package over any limit. A file that is not a
    readable zip archive passes, so the adapter's own open reports it as it
    always has; a failure to read the file is a plain ``ValueError``.
    """
    try:
        with zipfile.ZipFile(path) as archive:
            members = archive.infolist()
    except zipfile.BadZipFile as exc:
        if is_disk_fault(exc):
            raise ValueError(
                f"Failed to read package {path}: {exc.__context__}"
            ) from exc.__context__
        return
    except OSError as exc:
        # This process failing to reach the file, not the file: a plain
        # ValueError, as the adapters report the same failure.
        raise ValueError(f"Failed to read package {path}: {exc}") from exc
    if len(members) > _MAX_PACKAGE_MEMBERS:
        raise SourceReadError(f"Package {path} has more members than the limit allows")
    total = 0
    for member in members:
        total += member.file_size
        if (
            member.file_size >= _RATIO_CHECKED_FROM_BYTES
            and member.file_size > _MAX_MEMBER_RATIO * max(member.compress_size, 1)
        ):
            raise SourceReadError(f"Package {path} has a member past the compression-ratio limit")
    if total > _MAX_PACKAGE_UNCOMPRESSED_BYTES:
        raise SourceReadError(f"Package {path} exceeds the uncompressed-size limit")

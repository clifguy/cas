"""Pydantic v2 models derived from the SAGE Core API OpenAPI specification.

lifecycle_status is str (not enum) because vaults define domain-specific
extensions like 'filed' that aren't in the base enum.
"""

import enum
import math
import re
import uuid
from dataclasses import dataclass
from datetime import date, datetime
from typing import Annotated, Any, Literal, Union

from pydantic import (
    MISSING,
    AfterValidator,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    GetJsonSchemaHandler,
    PlainValidator,
    PrivateAttr,
    SerializeAsAny,
    StringConstraints,
    TypeAdapter,
    model_validator,
)
from pydantic.json_schema import JsonSchemaValue
from pydantic_core import PydanticCustomError

from sage.build_info import VERSION_WITH_BUILD
from sage.models.coverage import AbstractionQuality as AbstractionQuality
from sage.models.coverage import CoverageCount as CoverageCount
from sage.models.coverage import CoverageDimension as CoverageDimension
from sage.models.coverage import CoverageManifest as CoverageManifest
from sage.models.coverage import CoverageRange as CoverageRange
from sage.models.coverage import ProcessingCoverage
from sage.models.coverage import ProcessingIdentity as ProcessingIdentity
from sage.models.coverage import SelectionSummary as SelectionSummary
from sage.models.enums import (
    CatalogSortBy,
    DryRunValidator,
    FacetField,
    PipelineStatus,
    RationaleKind,
    ReabstractOutcome,
    ResolutionPolicy,
    ResponseMode,
    RetrievalMode,
    RetrievalScope,
    RetrievalTarget,
    SortOrder,
    SourceType,
    StalenessBasis,
    TraversalDirection,
    VaultUnavailableReason,
)
from sage.models.error_contract import build_models as _build_error_models
from sage.models.error_contract import select_detail as _select_error_detail
from sage.models.legacy_form import detect_legacy_form

# ---------------------------------------------------------------------------
# Shape-bearing primitive aliases.
#
# Pattern: each alias pairs a regex/parse helper with an ``Annotated``
# alias applied at every request-model field carrying that shape. The
# absence of an alias on a field with a known shape contract is the
# anomaly we want reviewers to notice.
#
# Each alias also carries a ``PublishedShape`` stating its rule to the
# schema, built from the same pattern constant its validator compiles.
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PublishedShape:
    """The shape an alias states to a schema generator, and nothing more.

    An ``AfterValidator`` is opaque to JSON Schema, so an alias carries this
    marker beside its validator to publish the rule it enforces. The marker
    constrains nothing: a ``Field(pattern=...)`` would run before the
    validator and refuse with a generic pattern error, where the validator
    raises the alias's own code.

    ``serialized_pattern`` is what a normalizing alias emits, published in
    place of ``pattern`` on a serialization schema: such an alias accepts
    more spellings than the single canonical one it returns.
    """

    pattern: str | None = None
    format: str | None = None
    serialized_pattern: str | None = None

    def __get_pydantic_json_schema__(
        self, core_schema: Any, handler: GetJsonSchemaHandler
    ) -> JsonSchemaValue:
        schema = handler(core_schema)
        pattern = self.pattern
        if handler.mode == "serialization" and self.serialized_pattern is not None:
            pattern = self.serialized_pattern
        if pattern is not None:
            schema["pattern"] = pattern
        if self.format is not None:
            schema["format"] = self.format
        return schema


def sendable_text(value: str) -> str:
    """``value`` with unpaired surrogates escaped, so a reply quoting it can be encoded."""
    return value.encode("utf-8", "backslashreplace").decode("utf-8")


# Document ID: 8 hex chars + "_" + slug, as sage/services/identity.py mints it.
DOCUMENT_ID_PATTERN = r"^[0-9a-f]{8}_[a-z0-9_]+$"
_DOCUMENT_ID_RE = re.compile(DOCUMENT_ID_PATTERN)


def _validate_document_id(v: str) -> str:
    """Reject-flavor validator for the document-id shape.

    A non-conforming value is rejected with a structured
    ``PydanticCustomError`` of type ``invalid_document_id`` rather than a
    bare ``ValueError``: the error carries the offending value in ``ctx``
    so the request-boundary translator can rebuild a caller-actionable
    ``invalid_document_id`` (400) envelope on both transports without
    parsing a raw validator message. The models layer cannot import the
    error classes (leaf-layer contract), hence the embedded ``ctx``.
    """
    if not _DOCUMENT_ID_RE.fullmatch(v):
        raise PydanticCustomError(
            "invalid_document_id",
            "document_id {value} is not a well-formed document id "
            "(expected 8 hex characters, an underscore, then a lowercase "
            "alphanumeric/underscore slug)",
            {
                "document_id": sendable_text(v),
                "value": sendable_text(v),
                "expected_pattern": _DOCUMENT_ID_RE.pattern,
            },
        )
    return v


DocumentIdStr = Annotated[
    str, AfterValidator(_validate_document_id), PublishedShape(pattern=DOCUMENT_ID_PATTERN)
]


def _validate_edge_id(v: str) -> str:
    try:
        return str(uuid.UUID(v))
    except ValueError as exc:
        raise PydanticCustomError(
            "invalid_edge_id",
            "edge_id {value} is not a well-formed edge id (expected {expected})",
            {"argument": "edge_id", "value": sendable_text(v), "expected": "an RFC 4122 UUID"},
        ) from exc


EdgeIdStr = Annotated[str, AfterValidator(_validate_edge_id), PublishedShape(format="uuid")]


SHA256_PATTERN = r"^sha256:[0-9a-f]{64}$"
_SHA256_RE = re.compile(SHA256_PATTERN)

# Every spelling ``Sha256Str`` accepts: the prefix optional, the digest in
# either case. It returns the one canonical spelling ``SHA256_PATTERN`` names.
SHA256_INPUT_PATTERN = r"^(sha256:)?[0-9a-fA-F]{64}$"


def canonicalize_sha256(v: str) -> str:
    """Return the canonical `sha256:` + lowercase-hex spelling of a digest.

    Shape is not checked: this only rewrites spelling, so a malformed value
    comes back malformed. Callers that need the shape enforced annotate with
    `Sha256Str`, which applies this and then validates.

    Exported for the two places that must canonicalize *outside* a model:
    values read from a raw storage row, which never crossed the alias, and
    values compared before model construction. Comparing either raw would
    read a non-canonical spelling as a difference.
    """
    candidate = v if v.startswith("sha256:") else f"sha256:{v}"
    return "sha256:" + candidate[len("sha256:") :].lower()


def _validate_sha256(v: str) -> str:
    """Normalize a content hash to `sha256:` + 64 lowercase hex digits.

    Digests reach the boundary in several equivalent spellings: the
    canonical prefixed form, bare hex (what `hashlib.sha256().hexdigest()`
    returns), and either of those with the digest uppercased. Hex is
    case-insensitive and the prefix is implied, so all four denote the same
    digest; storage resolves hashes by SQL equality against the canonical
    form, so a non-canonical spelling would silently match nothing. This
    validator accepts them all and returns the single canonical form.

    Only the digest is lowercased and nothing is stripped, so an uppercase
    algorithm prefix, a whitespace-padded value, a wrong-length digest, and
    a non-hex digest all still reject. Flavor: normalize.
    """
    candidate = canonicalize_sha256(v)
    if not _SHA256_RE.fullmatch(candidate):
        raise PydanticCustomError(
            "invalid_sha256",
            "sha256 {value} is not a well-formed content hash (expected {expected})",
            {
                "argument": "sha256",
                # The caller's own string, not the normalization attempt --
                # CAS-ADR-040 requires the error to name the offending value.
                "value": sendable_text(v),
                "expected": "'sha256:' followed by 64 lowercase hex characters",
            },
        )
    return candidate


Sha256Str = Annotated[
    str,
    AfterValidator(_validate_sha256),
    PublishedShape(pattern=SHA256_INPUT_PATTERN, serialized_pattern=SHA256_PATTERN),
]


_DOCUMENT_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _validate_document_date(v: str | None) -> str | None:
    """Reject values that are not a YYYY-MM-DD calendar date.

    The substrate stores ``document_date`` as a calendar-date string and
    every internal write path (filename parser, source_modified_at
    fallback) produces YYYY-MM-DD by construction. Caller-supplied
    values flow through verbatim, so a strict regex check at the
    boundary stops datetime-ISO strings (``2026-05-05T00:00:00Z``) from
    poisoning downstream readers that parse with ``strptime``. The
    follow-up calendar-validity check (``date.fromisoformat``) rejects
    shape-valid-but-impossible strings like ``2026-02-30``.
    """
    if v is None:
        return v
    if not _DOCUMENT_DATE_RE.fullmatch(v):
        raise PydanticCustomError(
            "invalid_document_date",
            "document_date {value} is not a well-formed date (expected {expected})",
            {
                "argument": "document_date",
                "value": sendable_text(v),
                "expected": "a YYYY-MM-DD calendar date",
            },
        )
    try:
        date.fromisoformat(v)
    except ValueError as exc:
        raise PydanticCustomError(
            "invalid_document_date",
            "document_date {value} is not a valid calendar date (expected {expected})",
            {
                "argument": "document_date",
                "value": sendable_text(v),
                "expected": "a YYYY-MM-DD calendar date",
            },
        ) from exc
    return v


# The format sits on the string arm, so an absent date still publishes as null.
DocumentDateStr = Annotated[
    Annotated[str, PublishedShape(format="date")] | None,
    AfterValidator(_validate_document_date),
]


VAULT_ID_PATTERN = r"^[a-z0-9][a-z0-9_-]{0,63}$"
_VAULT_ID_RE = re.compile(VAULT_ID_PATTERN)


def _validate_vault_id(v: str) -> str:
    """Reject vault ids that do not match the slug shape contract.

    A ``vault_id`` is used as a filesystem path segment under
    ``~/sage_vaults/{vault_id}/`` and as a primary key in the loaded
    vault registry. The shape is a lowercase slug: ASCII alphanumeric
    plus underscore and hyphen, starting with alphanumeric, max 64
    chars. The producing source is the directory name on disk; this
    validator stops path-traversal and mixed-case caller input from
    propagating to filesystem and registry lookups downstream.
    Flavor: reject.
    """
    if not _VAULT_ID_RE.fullmatch(v):
        raise PydanticCustomError(
            "invalid_vault_id",
            "vault_id {value} is not a well-formed vault id (expected {expected})",
            {
                "argument": "vault_id",
                "value": sendable_text(v),
                "expected": "a lowercase slug of ASCII alphanumerics, underscore, "
                "or hyphen, starting alphanumeric, at most 64 characters",
            },
        )
    return v


VaultIdStr = Annotated[
    str, AfterValidator(_validate_vault_id), PublishedShape(pattern=VAULT_ID_PATTERN)
]

# A file's zero-based position in a batch ingest. One shape declared once:
# the progress events and the summary's per-file error entries both carry
# it, and they must agree on its bound.
BatchFileIndex = Annotated[int, Field(ge=0)]


# ---------------------------------------------------------------------------
# Shared response primitives
# ---------------------------------------------------------------------------


class FieldChange(BaseModel):
    """A single field-level delta inside a dry-run response.

    Used by `UpdateMetadataResponse`, `SetLifecycleResponse`,
    `BulkLifecycleItemResult`, and `BulkMetadataItemResult` to enumerate
    the would-be deltas a dry-run would persist on a real run.

    `path` uses dotted notation for nested keys. Top-level scalar fields
    use the bare field name (`"title"`, `"lifecycle_status"`); nested
    keys inside `tier3_metadata` use the dotted form
    (`"tier3_metadata.severity"`). Collection fields like `tags` carry
    the full ordered before/after lists in `before` / `after`, not patch
    operations — callers can compute the add/remove diff themselves.

    `before` is the pre-patch value; `None` when the path was absent
    before the patch. `after` is the would-be post-patch value; `None`
    when the path is removed by the patch (e.g., a `tier3_metadata`
    unset).

    Populated only on dry-run responses. Real-run responses carry
    `changes is None`. Non-None `changes` therefore unambiguously means
    "this was a dry-run that computed deltas."
    """

    model_config = ConfigDict(extra="forbid")

    path: str = Field(
        description=(
            "Dotted path to the changed field (e.g., `title`, "
            "`lifecycle_status`, `tier3_metadata.severity`, `tags`)."
        )
    )
    before: Any = Field(
        default=None,
        description=(
            "Pre-patch value at `path`, or null if the path was absent "
            "before the patch. Type matches the underlying field "
            "(string, list, object, etc.)."
        ),
    )
    after: Any = Field(
        default=None,
        description=(
            "Would-be post-patch value at `path`, or null if the path "
            "is removed by the patch. Type matches the underlying field."
        ),
    )


# ---------------------------------------------------------------------------
# Core entities
# ---------------------------------------------------------------------------


def _jsonb_storable_text(value: str) -> str:
    """Refuse text the database cannot hold: a NUL or an unpaired surrogate."""
    if "\x00" in value:
        raise ValueError("must not contain a NUL character")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError("must be valid Unicode text") from exc
    return value


def jsonb_storable_value(value: Any) -> Any:
    """Refuse a JSON value whose keys, strings or numbers the database cannot hold."""
    if isinstance(value, str):
        _jsonb_storable_text(value)
    elif isinstance(value, float) and not math.isfinite(value):
        raise ValueError("must not contain NaN or an infinity")
    elif isinstance(value, dict):
        for key, member in value.items():
            jsonb_storable_value(key)
            jsonb_storable_value(member)
    elif isinstance(value, list):
        for member in value:
            jsonb_storable_value(member)
    return value


_JsonbTextStr = Annotated[str, AfterValidator(_jsonb_storable_text)]

#: A recorded reason for processing a document again, compared without the
#: space around it.
_ReprocessingDecisionStr = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=512),
    AfterValidator(_jsonb_storable_text),
]
_JsonbObject = Annotated[dict, AfterValidator(jsonb_storable_value)]


class RelocationPointer(BaseModel):
    """Where a document's counterpart lives after a relocation between vaults.

    Recorded on both sides of a move: the destination's chain root carries
    a pointer at the origin, and the origin's retired head carries one at
    the destination. Nothing in the engine follows either. No traversal,
    retrieval, dependency, or reconciliation path consults a pointer, so
    the consumer is a reasoning caller that can weigh a hint, retry, and
    ask -- which is what lets the shape do without a global document
    coordinate, since the substrate has none to offer (CAS-ADR-050).

    That fixes what each member is worth. `vault_id` and `server_address`
    narrow a search without settling it: a vault identifier is unique
    within an installation rather than across installations, and an
    address is a deployment fact. `source_content_hash` is the member that
    confirms, because it names bytes that demonstrably passed through both
    sides, so a caller arriving from either direction can check that it
    landed where the pointer meant.

    The digest names the bytes that *travelled* -- the copy the origin
    served and the destination received -- rather than either vault's
    original delivery, and each half is made to prove it locally at the
    moment it writes. Neither check follows the pointer or reaches the
    counterpart, which is what keeps them available across deployments.

    What each half accounts for differs. The destination knows exactly
    what it received, so it admits one value. The origin admits either
    digest it records -- its source provenance digest or its as-stored
    digest -- because it cannot know which of its two byte-sets the caller
    took: a caller still holding the file it originally ingested relocates
    that, while a caller that does not fetches what the vault serves,
    which is the retained copy. Where a binding rewrites its copy at rest
    the second is the ordinary case, and admitting only the first would
    refuse every relocation out of such a vault.

    What the pair establishes is byte lineage, not content equality. A
    relocation hands the destination exactly the bytes the origin served,
    so what a reader sees is preserved by the composition and by the
    storage binding's contract rather than asserted here.
    """

    # Reached from requests and responses alike, and published as a single
    # component in its accepting form: rendering each mode separately would
    # split it, since ``source_content_hash`` states a different pattern per
    # mode. The accepting pattern is true of every digest the server returns.
    model_config = ConfigDict(extra="forbid", json_schema_mode_override="validation")

    vault_id: VaultIdStr = Field(
        description=(
            "The counterpart vault's identifier. Unique within an "
            "installation rather than across installations, so it narrows "
            "a search rather than settling one."
        ),
    )
    document_id: DocumentIdStr = Field(
        description=(
            "The counterpart document's identifier, minted by and local to the counterpart vault."
        ),
    )
    server_address: _JsonbTextStr | None = Field(
        default=None,
        description=(
            "Where the counterpart vault answered at the time of the "
            "relocation. A deployment fact rather than an identity: one "
            "vault is reachable at different addresses under different "
            "profiles, and a workstation's loopback address is common to "
            "every workstation. Null when the caller composed both halves "
            "against a single deployment and has no distinguishing "
            "address to record."
        ),
    )
    source_content_hash: Sha256Str = Field(
        description=(
            "The SHA-256 of the bytes that travelled between the two "
            "vaults. The one member that confirms rather than hints: a "
            "caller arriving from either direction matches it to know it "
            "reached the document the pointer meant. Checked at write "
            "time on both halves against digests each already records, so "
            "a pointer neither side accounts for is refused rather than "
            "stored. The destination accounts for the bytes it was "
            "delivered; the origin accounts for either its provenance "
            "digest or its as-stored digest, which differ where its store "
            "rewrites its copy at rest."
        ),
    )
    relocated_at: datetime = Field(
        description=(
            "When the relocation was performed, as recorded by the caller "
            "that composed it. The two sides are written by separate "
            "calls, so their timestamps are close rather than identical."
        ),
    )

    @classmethod
    def from_stored(cls, raw: object) -> "RelocationPointer | None":
        """Build a pointer from a stored JSON object, or None for an absent one.

        A storage layer hands back whatever its driver deserialized the
        column to: a mapping for a populated pointer, None for a column
        that was never written. Every read path goes through here rather
        than trusting the mapping, so a pointer written by an older
        release is validated on the way out and a malformed one surfaces
        at the read that found it.
        """
        if raw is None:
            return None
        return cls.model_validate(raw)


AGENT_NAME_PATTERN = r"^[a-z0-9][a-z0-9._-]{0,63}$"

# The name an agent is recorded under (CAS-ADR-056): lowercase letters,
# digits, '.', '_' and '-', 1 to 64 characters, starting alphanumeric.
AgentNameStr = Annotated[str, Field(pattern=AGENT_NAME_PATTERN)]

TIER3_FIELD_REF_PATTERN = r"^tier3:[A-Za-z0-9_]+$"

# A typed-metadata (tier3) field named where a fixed field name is otherwise
# expected -- a facet field or a catalog sort key (CAS-ADR-028).
Tier3FieldRefStr = Annotated[str, Field(pattern=TIER3_FIELD_REF_PATTERN)]


def _vocabulary_or_tier3_field(vocabulary: type[enum.Enum]) -> Any:
    """A closed name vocabulary that also admits a ``tier3:<field>`` reference.

    Published as the union of the two, but validated as one type: a smart
    union would report a refusal once per arm, located on an arm's internal
    tag rather than on the caller's value, and its message would name the
    closed vocabulary alone. This refusal is located on the value and names
    both forms, so it reads as the repair it asks for.
    """
    names = [member.value for member in vocabulary]
    accepted = ", ".join(repr(name) for name in names) + " or 'tier3:<field>'"

    def validate(value: object) -> object:
        if isinstance(value, vocabulary):
            return value
        if isinstance(value, str):
            if value in names:
                return vocabulary(value)
            if re.fullmatch(TIER3_FIELD_REF_PATTERN, value):
                return value
        raise PydanticCustomError("enum", f"Input should be {accepted}")

    return Annotated[
        vocabulary | str,
        PlainValidator(validate, json_schema_input_type=vocabulary | Tier3FieldRefStr),
    ]


FacetFieldRef = _vocabulary_or_tier3_field(FacetField)
CatalogSortKey = _vocabulary_or_tier3_field(CatalogSortBy)

# The published description of a write's optional ``agent`` argument.
AGENT_ARGUMENT_DESCRIPTION = (
    "The agent making this write, as you name it: 1 to 64 of a-z, 0-9, "
    "'.', '_' and '-', starting with a letter or digit. Recorded as "
    "asserted and never verified, in place of the agent the User-Agent "
    "names."
)


class AssertedAgent(BaseModel):
    """An agent a write was attributed to, as the caller asserted it.

    Recorded as given and never verified; ``trust`` is always ``asserted``
    (CAS-ADR-056).
    """

    model_config = ConfigDict(extra="forbid")

    name: AgentNameStr = Field(
        description=(
            "The agent's name: lowercase letters, digits, '.', '_' or '-', "
            "starting with a letter or digit."
        ),
    )
    trust: Literal["asserted"] = Field(
        default="asserted",
        description=(
            "How SAGE knows the agent: always asserted, meaning the caller named "
            "it and nothing verified it."
        ),
    )
    source: Literal["header", "parameter"] = Field(
        description=(
            "Where the name came from: parameter for a write tool's agent "
            "argument, header for the request's User-Agent product name."
        ),
    )


class MediaCaptureLocation(BaseModel):
    """Where a media recording was captured, as the recording itself declares."""

    model_config = {"extra": "forbid"}

    # Finite numbers only throughout the record: it is stored as jsonb, which
    # has no representation for NaN or infinity.
    latitude: float = Field(ge=-90, le=90, description="Latitude in decimal degrees (WGS 84).")
    longitude: float = Field(ge=-180, le=180, description="Longitude in decimal degrees (WGS 84).")
    altitude: float | None = Field(
        default=None,
        allow_inf_nan=False,
        description="Altitude in metres, when the recording declares one.",
    )


# A bare ``type/subtype`` media type: RFC 6838 restricted names, no parameters.
# The value is served as a response's Content-Type, so whitespace, separators
# and control characters are excluded by construction.
MEDIA_TYPE_PATTERN = (
    r"^[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]{0,126}/[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]{0,126}$"
)

MediaTypeStr = Annotated[str, Field(pattern=MEDIA_TYPE_PATTERN)]


class MediaTrack(BaseModel):
    """One audio or video track of a recording, as its container declares it."""

    model_config = {"extra": "forbid"}

    kind: Literal["audio", "video"] = Field(description="Whether the track carries audio or video.")
    codec: Annotated[_JsonbTextStr, Field(min_length=1, max_length=64)] = Field(
        description=(
            "The track's encoding as its container names it: an ISO base media "
            "sample entry code such as avc1 or mp4a, a Matroska codec ID such as "
            "V_VP9, or a format name such as mp3, flac, vorbis, opus or pcm."
        ),
    )
    sample_rate_hz: int | None = Field(
        default=None, ge=1, description="Audio sampling rate in hertz."
    )
    channels: int | None = Field(default=None, ge=1, description="Audio channel count.")
    bit_depth: int | None = Field(
        default=None, ge=1, description="Bits per audio sample, where the encoding fixes one."
    )
    frame_rate: float | None = Field(
        default=None,
        gt=0,
        allow_inf_nan=False,
        description="Average video frames per second.",
    )


class MediaProperties(BaseModel):
    """Intrinsic properties of a media recording (CAS-ADR-061).

    System-populated by the source adapter from the retained bytes. They are
    facts the recording carries about itself, not authored text: they never
    satisfy a match, and no metadata write can set them.
    """

    model_config = {"extra": "forbid"}

    media_type: MediaTypeStr = Field(
        description="Declared media type of the retained recording, such as image/png.",
    )
    width: int | None = Field(
        default=None, ge=0, description="Frame width in pixels, for an image or video."
    )
    height: int | None = Field(
        default=None, ge=0, description="Frame height in pixels, for an image or video."
    )
    duration_seconds: float | None = Field(
        default=None,
        ge=0,
        allow_inf_nan=False,
        description="Playing time in seconds, for audio or video.",
    )
    bitrate_bps: int | None = Field(
        default=None,
        ge=0,
        description=(
            "Average bit rate in bits per second: as an MP3 or WAV stream declares it, "
            "otherwise the file's size over its duration."
        ),
    )
    tracks: list[MediaTrack] = Field(
        default_factory=list,
        max_length=64,
        description=(
            "The recording's audio and video tracks in container order; empty for an image."
        ),
    )
    capture_time: AwareDatetime | None = Field(
        default=None,
        description=(
            "When the recording was captured, as it declares, with its UTC offset. "
            "Unset when the recording declares no offset."
        ),
    )
    capture_location: MediaCaptureLocation | None = Field(
        default=None, description="Where the recording was captured, as it declares."
    )
    capture_device: _JsonbTextStr | None = Field(
        default=None,
        description=(
            "The capturing device, as the recording names it. Contains no NUL "
            "character, which the stored record cannot hold."
        ),
    )


_MEDIA_PROPERTIES_DESCRIPTION = (
    "System-populated intrinsic properties of a media recording (CAS-ADR-061); "
    "null for every other source type. Not authored text and never matched; "
    "metadata writes cannot set it."
)


class Document(BaseModel):
    processing_coverage: ProcessingCoverage = Field(
        default_factory=ProcessingCoverage,
        description=(
            "System-owned achieved processing coverage; "
            "unknown evidence does not imply completeness."
        ),
    )
    media_properties: MediaProperties | None = Field(
        default=None, description=_MEDIA_PROPERTIES_DESCRIPTION
    )
    id: DocumentIdStr = Field(
        description="Immutable, assigned at creation (short hash + hint from title)."
    )
    title: str = Field(description="Human-readable display name, editable via update_metadata.")
    source_type: SourceType = Field(description="Source artifact format of the original file.")
    source_path: str = Field(
        description="Location of the original artifact (local file path or URI)."
    )
    lifecycle_status: str = Field(
        description=(
            "Current lifecycle state. Uses the base LifecycleStatus "
            "enum plus any vault-defined extensions."
        ),
    )
    version_label: str | None = Field(
        default=None,
        description="Human-readable version indicator (v1, v2, draft, final, etc.).",
    )
    project: str | None = Field(
        default=None,
        description="Project or workstream identifier.",
    )
    tags: list[str] = Field(
        default_factory=list,
        description="Freeform tags, extractable from YAML frontmatter or assigned manually.",
    )
    authority_scope: str | None = Field(
        default=None,
        description="Content domain this document governs, if authoritative.",
    )
    doc_type: str | None = Field(
        default=None,
        description=(
            "Vault-configured document type (Tier 2 metadata). Values are "
            "defined in the vault's document_types configuration."
        ),
    )
    source_content_hash: Sha256Str = Field(
        description=(
            "Hash of the source file content delivered at ingest "
            "(provenance). The SHA-256 of the bytes the caller delivered, so a "
            "caller holding the original can match it whatever the store did "
            "to its copy; duplicate detection matches it or "
            "stored_content_hash."
        )
    )
    stored_content_hash: Sha256Str | None = Field(
        default=None,
        description=(
            "SHA-256 of the source bytes as retained by the vault-source store. "
            "Equal to `source_content_hash` when the store keeps the delivered "
            "bytes verbatim, and different when the binding rewrites the copy at "
            "rest (CAS-ADR-043). The source-file integrity audit compares the "
            "retained copy against this value, falling back to "
            "`source_content_hash` when it is null. Null identifies a document "
            "ingested before the two hashes were recorded separately; for those "
            "the provenance hash is the as-stored hash and the delivered-byte "
            "hash is unrecoverable. Later Office metadata rewrites can differ "
            "from this digest. The audit also checks the package fingerprint."
        ),
    )
    adapter_version: str = Field(
        description=(
            "Version of the source adapter whose output the document's stored passages "
            "are: the adapter of its last ingestion or recompute_pipeline, or of a later "
            "migrate_vault that brought the passages current with that adapter."
        )
    )
    created_by: str = Field(
        description=(
            "Who created this document. Where the creating request authenticated, "
            "the authenticated principal's stable key: for a user, <tenant id>:<object "
            "id> (the token's subject stands in for a missing object id, and its "
            "issuer for a missing tenant, as <issuer>#<id>), which a rename leaves "
            "unchanged; for an application, app:<client id>. Otherwise the "
            "caller-supplied created_by, or the vault owner. The user's display name "
            "is in created_by_name."
        )
    )
    created_by_name: str | None = Field(
        default=None,
        description=(
            "The creating user's display name as their token carried it at creation "
            "time: a snapshot, never a key, so it is not a filter and can differ from "
            "the name the same principal carries later. Null where the token carries "
            "no name, for an application, without authentication, and on documents "
            "created before it was recorded."
        ),
    )
    created_at: datetime = Field(description="Creation timestamp.")
    last_modified_by: str = Field(
        description=(
            "Who made the most recent modification, recorded the same way as "
            "created_by: the authenticated principal where the request "
            "authenticated, otherwise the writer the operation supplied, or the "
            "vault owner. Set to created_by at document creation; updated on "
            "metadata changes, lifecycle transitions including supersession, "
            "and forced re-ingestion."
        )
    )
    last_modified_by_name: str | None = Field(
        default=None,
        description=(
            "The most recent modifier's display name as their token carried it at "
            "that write: a snapshot, never a key, recorded the same way as "
            "created_by_name and updated with last_modified_by."
        ),
    )
    created_client: str | None = Field(
        default=None,
        description=(
            "The client application the creating request came through: its name "
            "in the deployment's client map, or its client id where the map names "
            "none. Derived by the server from the validated token, so it is "
            "verified, and no parameter sets it. Null where the request did not "
            "authenticate, and on documents created before clients were recorded."
        ),
    )
    created_agent: AssertedAgent | None = Field(
        default=None,
        description=(
            "The agent that created this document, as the caller asserted it: the "
            "write's agent argument, otherwise the product the request's "
            "User-Agent names. Marked asserted and never verified. Null where "
            "neither named an agent, and on documents created before agents were "
            "recorded."
        ),
    )
    last_modified_client: str | None = Field(
        default=None,
        description=(
            "The client application the most recent modification came through, "
            "recorded the same way as created_client and updated with "
            "last_modified_by."
        ),
    )
    last_modified_agent: AssertedAgent | None = Field(
        default=None,
        description=(
            "The agent that made the most recent modification, asserted the same "
            "way as created_agent and updated with last_modified_by."
        ),
    )
    updated_at: datetime = Field(description="Last modification timestamp.")
    version_token: str = Field(
        default="1",
        description=(
            "The document's version, an opaque string. Pass it as "
            "`expected_version` to a metadata patch or as "
            "`expected_head_version` to a supersede. It advances on every "
            "metadata patch, lifecycle transition, supersede and content "
            "replacement, and not on pipeline work (status changes, indexing, "
            "abstraction, re-projection), so a value read while the pipeline "
            "runs stays valid."
        ),
    )
    projected_at: datetime | None = Field(
        default=None,
        description="Last time the source adapter ran against this source.",
    )
    indexed_at: datetime | None = Field(
        default=None,
        description=(
            "Last time projection was chunked and embedded into content store. "
            "Set atomically with passage publication; null until indexing publishes. "
            "Legacy recovery may compare this with projected_at to distinguish retained "
            "older passages; newly admitted work uses an internal durable stage checkpoint. "
            "Not updated by abstraction (Stage 3)."
        ),
    )
    source_modified_at: datetime | None = Field(
        default=None,
        description=(
            "Modification timestamp of the source file at time of ingestion. "
            "Extracted by source adapters from filesystem metadata (st_mtime). "
            "Null for non-file sources or when the adapter does not provide it."
        ),
    )
    document_date: DocumentDateStr = Field(
        default=None,
        description=(
            "Authoritative content date in YYYY-MM-DD format. Derived from "
            "the filename date code when present, falling back to the date "
            "portion of source_modified_at. Null for non-file sources when "
            "neither is available."
        ),
    )
    semantic_abstract: str | None = Field(
        default=None,
        description=(
            "Nullable discovery description of what the source says: generated prose, or, "
            "under hybrid publication, complete quoted units of the source's projected text "
            "when no generated prose is admissible. How much of the source it rests on, "
            "what SAGE measured, and its "
            "quality are reported in processing_coverage, and SAGE adds none of them to this "
            "text; an abstract published by an earlier release can still mention them until "
            "it is regenerated. Null when disabled, pending, skipped or unavailable, including "
            "completed abstraction without an admissible fallback. Unknown historical "
            "quality does not mean screened. Published at ingestion Stage 3 and regenerated "
            "on re-ingestion (CAS-ADR-011, CAS-ADR-020)."
        ),
    )
    pipeline_status: PipelineStatus = Field(
        default=PipelineStatus.PROJECTION_COMPLETE,
        description="Current state of the three-stage ingestion pipeline.",
    )
    pipeline_error: str | None = Field(
        default=None,
        description=(
            "Why the pipeline did not succeed. When pipeline_status is "
            '"failed", the error message from the failing pipeline stage '
            "(projection, indexing, or abstraction); when it is "
            '"abstraction_interrupted", which work was dropped and why. Null '
            "when the pipeline has neither failed nor been interrupted, and "
            "cleared when the document next reaches a successful terminal "
            "pipeline_status, so a recovered document carries no record of "
            "what it recovered from."
        ),
    )
    tier3_metadata: dict | None = Field(
        default=None,
        description=(
            "Source-type-specific metadata (Tier 3). Structure varies "
            "by source_type. Stored as key-value pairs in the graph "
            "store."
        ),
    )
    adapter_config: dict | None = Field(
        default=None,
        description=(
            "The adapter configuration the ingest request supplied, as it was "
            "given, before it was deep-merged over the vault's adapter "
            "defaults. Re-projecting the source merges it over the vault's "
            "current defaults again, so the stored passages keep the shape "
            "the request gave them. Null when the request supplied none. A "
            "force re-ingest replaces it, and a supersession does not carry "
            "it forward: it describes how this version's passages were "
            "projected."
        ),
    )
    metadata_confirmed: bool = Field(
        default=False,
        description=(
            "True when the document's metadata has been confirmed (no "
            "filename inference needed or inferred values have been reviewed). "
            "False marks the document as pending in the metadata-review queue."
        ),
    )
    relocated_from: RelocationPointer | None = Field(
        default=None,
        description=(
            "Where this document was before it relocated into this vault, "
            "set on the chain root the relocation created and null on every "
            "document that was ingested here in the ordinary way. A "
            "supersession does not carry it forward: it records a fact about "
            "the version it sits on, and a later version was not itself "
            "relocated."
        ),
    )
    relocated_to: RelocationPointer | None = Field(
        default=None,
        description=(
            "Where this document went when it relocated out of this vault, "
            "set on the chain head the relocation retired and null "
            "otherwise. Written by the same call that moves the head to the "
            "relocated lifecycle state, so the state and the pointer cannot "
            "disagree."
        ),
    )


#: Shared by the two summary shapes, which must tell a caller the same thing.
_SUMMARY_VERSION_DESCRIPTION = (
    "The document's version, an opaque string equal to the `version_token` "
    "`get_document` returns. Compare two reads for equality, never order: a "
    "different value means the document changed. Pass it as `expected_version` "
    "to a metadata patch or as `expected_head_version` to a supersede. Pipeline "
    "work does not advance it."
)


class DocumentSummary(BaseModel):
    """Compact document representation for list and search results."""

    processing_coverage: ProcessingCoverage = Field(
        default_factory=ProcessingCoverage,
        description=(
            "System-owned achieved processing coverage; "
            "unknown evidence does not imply completeness."
        ),
    )
    media_properties: MediaProperties | None = Field(
        default=None, description=_MEDIA_PROPERTIES_DESCRIPTION
    )
    id: DocumentIdStr = Field(description="Unique document identifier.")
    title: str = Field(description="Human-readable document title.")
    lifecycle_status: str = Field(
        description="Current lifecycle state of the document (active, archived, etc.)."
    )
    # Required, with no default: a projection that dropped the token must fail
    # rather than report the first version.
    version_token: str = Field(description=_SUMMARY_VERSION_DESCRIPTION)
    source_type: SourceType = Field(description="Source artifact format.")
    source_path: str | None = Field(
        default=None, description="Location of the original artifact, when present."
    )
    version_label: str | None = Field(
        default=None,
        description=(
            'Caller-supplied version label for the document (e.g. "v1.2"); '
            "null when no version is tracked."
        ),
    )
    project: str | None = Field(
        default=None,
        description=(
            "Project the document belongs to within the vault's domain; null when unscoped."
        ),
    )
    doc_type: str | None = Field(
        default=None,
        description=(
            "Vault-domain document type from the doc_types vocabulary; null when not classified."
        ),
    )
    tags: list[str] = Field(
        default_factory=list,
        description="Caller-supplied tags applied to the document.",
    )
    document_date: DocumentDateStr = Field(
        default=None,
        description=(
            "Authoritative content date in YYYY-MM-DD format (calendar date, "
            "not a UTC-anchored instant). Matches the on-disk Document.document_date "
            "shape — the projection passes the string through unchanged so the wire "
            "serialization stays a bare calendar date. Consumers that need a "
            "datetime parse it at the use site."
        ),
    )
    source_modified_at: datetime | None = Field(
        default=None,
        description="Source file modification timestamp at last ingestion.",
    )
    semantic_abstract: str | None = Field(
        default=None,
        description=(
            "Nullable discovery description of what the source says: generated prose, or, "
            "under hybrid publication, complete quoted units of the source's projected text "
            "when no generated prose is admissible. How much of the source it rests on, "
            "what SAGE measured, and its "
            "quality are reported in processing_coverage, and SAGE adds none of them to this "
            "text; an abstract published by an earlier release can still mention them until "
            "it is regenerated. Null when disabled, pending, skipped or unavailable, including "
            "completed abstraction without an admissible fallback. Unknown historical "
            "quality does not mean screened. Published at ingestion Stage 3 and regenerated "
            "on re-ingestion (CAS-ADR-011, CAS-ADR-020)."
        ),
    )
    tier3_metadata: dict | None = Field(
        default=None,
        description=(
            "Typed per-doc_type metadata (CAS-ADR-028). Opaque dict whose "
            "key set is determined by the document's doc_type tier3 schema; "
            "consumers should probe for keys defensively because the shape "
            "varies by doc_type. Null when the document carries no tier3 "
            "metadata, either because the doc_type declares no schema or "
            "because no values have been set. Surfaced on the projection "
            " so callers can read fields like ticket_priority or "
            "failure_class from a single catalog/semantic/keyword pass "
            "without follow-up get_document round-trips."
        ),
    )
    relocated_from: RelocationPointer | None = Field(
        default=None,
        description=(
            "Where the document was before it relocated into this vault; "
            "null on every document ingested here in the ordinary way. "
            "Surfaced on the projection so a caller recovering provenance "
            "can spot a relocated chain root from a catalog pass, without a "
            "follow-up get_document round-trip."
        ),
    )
    relocated_to: RelocationPointer | None = Field(
        default=None,
        description=(
            "Where the document went when it relocated out of this vault; "
            "null otherwise. Surfaced alongside relocated_from so one pass "
            "reports both directions."
        ),
    )

    @classmethod
    def from_document(cls, doc: "Document") -> "DocumentSummary":
        """Build a DocumentSummary from a Document.

        Single owner of the Document → DocumentSummary projection. Adding a
        field to DocumentSummary requires updating exactly one site; the
        exhaustive-fields test in tests/sage/test_retrieval.py fails closed
        if a future field is added to the schema but not to this factory.
        """
        # Normalize document_date to the strict YYYY-MM-DD calendar-date
        # string. Legacy records on disk may carry ISO-shape or malformed
        # values that the strict DocumentDateStr validator on the projection
        # field would reject; parse_document_date tolerantly handles those
        # (returning None for the truly unparseable), and strftime emits the
        # canonical calendar shape. The factory encapsulates this read-path
        # tolerance so the projection's published contract stays strict.
        from sage.utils.date_parsing import parse_document_date

        parsed_dd = parse_document_date(doc.document_date)
        document_date = parsed_dd.strftime("%Y-%m-%d") if parsed_dd else None

        return cls(
            processing_coverage=doc.processing_coverage,
            media_properties=doc.media_properties,
            id=doc.id,
            title=doc.title,
            lifecycle_status=doc.lifecycle_status,
            version_token=doc.version_token,
            source_type=doc.source_type,
            source_path=doc.source_path,
            version_label=doc.version_label,
            project=doc.project,
            doc_type=doc.doc_type,
            tags=doc.tags,
            document_date=document_date,
            source_modified_at=doc.source_modified_at,
            semantic_abstract=doc.semantic_abstract,
            tier3_metadata=doc.tier3_metadata,
            relocated_from=doc.relocated_from,
            relocated_to=doc.relocated_to,
        )

    @classmethod
    def from_traversal_row(cls, row: dict) -> "DocumentSummary":
        """Build a DocumentSummary from a graph-traversal CTE row dict.

        Single owner of the CTE-row → DocumentSummary projection per the
        *CAS Projection-Point Audit Conventions* steering document (cas
        vault, doc_type=steering_document). The exhaustive-fields test
        ``test_from_traversal_row_populates_every_document_summary_field``
        in ``tests/sage/test_graph_ops.py`` fails closed if a field is
        added to DocumentSummary but not wired through this factory.

        Sibling to ``from_document``: traversal hits flow through this
        path on the BH-101 hot path (per the *Projection-Point Closure
        Cohort — Canonical Decisions* reference document, routes
        directly from the row dict rather than reconstructing a Document
        per row). The two factories project to the same model from
        different source shapes; each owns its own exhaustive-fields
        test.

        Nullable storage-layer columns that may not be present on every
        CTE row (``d_source_path``, ``d_document_date``,
        ``d_source_modified_at``, ``d_semantic_abstract``,
        ``d_tier3_metadata``) are read via ``dict.get`` so older row
        shapes that pre-date column additions continue to project None
        without raising; the closure test populates every key non-null
        so factory-side drift on field additions is still surfaced.
        """
        import json

        # Normalize document_date to the strict YYYY-MM-DD calendar-date
        # string — same shape as from_document; see the comment there for
        # the read-path tolerance rationale.
        from sage.utils.date_parsing import parse_document_date

        source_modified_at_raw = row.get("d_source_modified_at")
        tags_raw = row.get("d_tags")
        parsed_dd = parse_document_date(row.get("d_document_date"))
        document_date = parsed_dd.strftime("%Y-%m-%d") if parsed_dd else None
        return cls(
            processing_coverage=row.get("d_processing_coverage") or ProcessingCoverage(),
            media_properties=row.get("d_media_properties"),
            id=row["doc_id"],
            title=row["d_title"],
            lifecycle_status=row["d_lifecycle_status"],
            version_token=row["d_version_token"],
            source_type=SourceType(row["d_source_type"]),
            source_path=row.get("d_source_path"),
            version_label=row["d_version_label"],
            project=row["d_project"],
            doc_type=row["d_doc_type"],
            tags=json.loads(tags_raw) if tags_raw else [],
            document_date=document_date,
            source_modified_at=(
                datetime.fromisoformat(source_modified_at_raw) if source_modified_at_raw else None
            ),
            semantic_abstract=row.get("d_semantic_abstract"),
            tier3_metadata=row.get("d_tier3_metadata"),
            relocated_from=RelocationPointer.from_stored(row.get("d_relocated_from")),
            relocated_to=RelocationPointer.from_stored(row.get("d_relocated_to")),
        )


#: The earliest date the full ``processing_coverage`` may stop being carried on
#: ``DocumentSummaryLight`` (CAS-ADR-008 clause 8).
LIGHT_ROW_COVERAGE_ADAPTATION: date = date(2027, 1, 4)


class DocumentSummaryLight(BaseModel):
    """Stripped DocumentSummary returned by ``search`` on a
    ``target="documents", mode="catalog"`` request, and by
    ``list_pending_metadata`` under ``response_mode="light"``.

    Two routes reach it. The caller asks, with ``response_mode="light"``;
    or the caller leaves ``response_mode`` unset and the full shape would
    have overrun the MCP inline budget, in which case the response is
    degraded to this shape and its ``hints`` says so. Either way the rows
    are these rows, and a caller that must not receive them says
    ``response_mode="full"``.

    Carries only the identity columns, the ``version_token`` that shows
    whether a document changed between two listings, and the two fields
    most callers need for triage (``doc_type`` and ``tier3_metadata``). Other
    DocumentSummary fields (source_type, source_path, version_label,
    project, tags, document_date, source_modified_at, semantic_abstract)
    are intentionally absent to keep bulk catalog enumerations inside
    the MCP inline-output budget. Callers who need the omitted fields
    pass ``response_mode="full"`` (returns ``DocumentSummary``) or fall
    back to ``get_document`` per id.

    The full ``processing_coverage`` carried here is deprecated
    (CAS-ADR-008): from ``LIGHT_ROW_COVERAGE_ADAPTATION`` this shape may
    carry a bounded coverage summary in its place, and every response
    carrying this shape warns the caller so. ``response_mode="full"`` and
    ``get_document`` keep the full object.
    """

    processing_coverage: ProcessingCoverage = Field(
        default_factory=ProcessingCoverage,
        description=(
            "Deprecated on this shape: from "
            f"{LIGHT_ROW_COVERAGE_ADAPTATION.isoformat()} it may be replaced here by "
            "a bounded coverage summary; response_mode='full' and get_document "
            "keep the full object. "
            "System-owned achieved processing coverage; "
            "unknown evidence does not imply completeness."
        ),
        json_schema_extra={"deprecated": True},
    )
    id: DocumentIdStr = Field(description="Unique document identifier.")
    title: str = Field(description="Human-readable document title.")
    lifecycle_status: str = Field(
        description="Current lifecycle state of the document (active, archived, etc.)."
    )
    # Required, with no default: a projection that dropped the token must fail
    # rather than report the first version.
    version_token: str = Field(description=_SUMMARY_VERSION_DESCRIPTION)
    doc_type: str | None = Field(
        default=None,
        description=(
            "Vault-domain document type from the doc_types vocabulary; null when not classified."
        ),
    )
    tier3_metadata: dict | None = Field(
        default=None,
        description=(
            "Typed per-doc_type metadata (CAS-ADR-028). Opaque dict whose "
            "key set is determined by the document's doc_type tier3 schema."
        ),
    )

    @classmethod
    def from_document(cls, doc: "Document") -> "DocumentSummaryLight":
        """Build a DocumentSummaryLight from a Document."""
        return cls(
            processing_coverage=doc.processing_coverage,
            id=doc.id,
            title=doc.title,
            lifecycle_status=doc.lifecycle_status,
            version_token=doc.version_token,
            doc_type=doc.doc_type,
            tier3_metadata=doc.tier3_metadata,
        )

    @classmethod
    def from_summary(cls, summary: "DocumentSummary") -> "DocumentSummaryLight":
        """Build a DocumentSummaryLight from an already-projected DocumentSummary.

        The sibling of ``from_document``, for the one caller that no longer
        holds the ``Document``: the inline-budget policy decides on the
        assembled response, after projection, and reaches the light shape from
        a ``DocumentSummary`` rather than from the row it came from. Every
        field here is a field of ``DocumentSummary``, so the two factories
        agree by construction on any document; ``tests/sage/test_retrieval.py``
        pins that agreement, and its exhaustive-fields sibling fails closed
        when a field is added to this model and not wired through here.
        """
        return cls(
            processing_coverage=summary.processing_coverage,
            id=summary.id,
            title=summary.title,
            lifecycle_status=summary.lifecycle_status,
            version_token=summary.version_token,
            doc_type=summary.doc_type,
            tier3_metadata=summary.tier3_metadata,
        )


class Edge(BaseModel):
    id: EdgeIdStr = Field(
        description=(
            "Unique edge identifier, auto-generated at creation. The "
            "production edges table enforces UNIQUE (source_id, target_id, "
            "edge_type), so at most one edge per natural-key triple ever exists; "
            "the id is still per-edge for retracted_edge_id targeting and for "
            "audit trails."
        )
    )
    source_id: DocumentIdStr = Field(description="Origin document ID.")
    target_id: DocumentIdStr | None = Field(
        default=None,
        description=(
            "Target document ID. Null on `retracts` edges, which target an "
            "edge instance rather than a document (see retracted_edge_id)."
        ),
    )
    edge_type: str = Field(description="Typed relationship between source and target.")
    resolution_policy: ResolutionPolicy | None = Field(
        default=None,
        description=(
            "Effective resolution policy, copied from the edge type's definition "
            "in the vault at edge creation time. Frozen on the row so later "
            "definition changes do not retroactively change resolution "
            "behavior for existing edges. Null when an Edge "
            "is constructed without policy resolution (e.g., the "
            "traversal-node Edge views returned by traverse)."
        ),
    )
    source_valid_from_version: str | None = Field(
        default=None,
        description=(
            "Document ID of the version on the source chain where this edge "
            "becomes applicable. Required for policies `transitive_source` "
            "and `transitive_both`; must be null for policy `none` (except "
            "`retracts`, which carries a one-sided anchor on the retracting "
            "chain)."
        ),
    )
    target_valid_from_version: str | None = Field(
        default=None,
        description=(
            "Document ID of the version on the target chain where this edge "
            "becomes applicable. Required for policy `transitive_both`; "
            "frozen at edge creation for policy `transitive_source` and "
            "copied from target_id; must be null for policy `none`."
        ),
    )
    valid_until_version: str | None = Field(
        default=None,
        description=(
            "Document ID marking the chain head at which this edge is "
            "tombstoned by a `merged_from` termination. Null on a live edge. "
            "Set atomically by the merge operation on predecessor edges. "
            "Resolution ignores tombstoned edges downstream of this version."
        ),
    )
    retracted_edge_id: EdgeIdStr | None = Field(
        default=None,
        description=(
            "Set only on `retracts` edges; identifies the edge instance "
            "being retracted. Null on all other edge types."
        ),
    )
    created_at: datetime = Field(description="Timestamp when the edge was created.")
    created_by: str | None = Field(
        default=None,
        description=(
            "Who created this edge, recorded as a document's created_by is: the "
            "authenticated principal where the request authenticated, otherwise "
            "the writer the operation recorded, or the vault owner. Null for an "
            "edge written outside a request, and on edges created before edge "
            "attribution was recorded."
        ),
    )
    created_by_name: str | None = Field(
        default=None,
        description=(
            "The creating user's display name as their token carried it when the "
            "edge was written: a snapshot, never a key, recorded as a document's "
            "created_by_name is. Null wherever that is, and wherever created_by is."
        ),
    )
    created_client: str | None = Field(
        default=None,
        description=(
            "The client application the edge's creating request came through, "
            "recorded as a document's created_client is. Verified; no parameter "
            "sets it. Null where created_by is null or the request did not "
            "authenticate."
        ),
    )
    created_agent: AssertedAgent | None = Field(
        default=None,
        description=(
            "The agent that created this edge, asserted as a document's "
            "created_agent is. Never verified. Null where no agent was named."
        ),
    )
    notes: str | None = Field(
        default=None,
        description="Optional annotation on why the relationship exists.",
    )
    rationale: str | None = Field(
        default=None,
        description=(
            "Decision rationale for this relationship. Particularly valuable "
            "on supersedes edges for capturing why the transition occurred "
            "(CAS-ADR-011)."
        ),
    )
    rationale_kind: RationaleKind = Field(
        default=RationaleKind.MANUAL,
        description=(
            "Typed discriminator for the rationale's provenance source. "
            "Promoted from the rationale-text prefix convention in "
            "CAS-ADR-019 to a typed, indexed column. Auto- "
            "inference paths stamp this explicitly; hand-curated edges "
            "and legacy rows take the default `manual`."
        ),
    )
    synced_from_version: DocumentIdStr | None = Field(
        default=None,
        description=(
            "The source-chain version (document id) the content was "
            "copied or derived from at the moment this edge was "
            "asserted. Semantically meaningful on `sync_target` (Tier 1, "
            "populated automatically at re-ingestion when the Tier-1 "
            "inference subsystem ships) and `derived_from` (Tier 3, "
            "agent-supplied via create_edge). Distinct from "
            "`source_valid_from_version`, which records chain-scoped "
            "edge visibility per CAS-ADR-017 — the two must not be "
            "conflated. Unset = explicit null; never inferred from chain "
            "anchors."
        ),
    )
    synced_from_content_hash: Sha256Str | None = Field(
        default=None,
        description=(
            "The source document's `source_content_hash` captured at "
            "the moment this edge was asserted. Optional companion to "
            "`synced_from_version`; recommended on derivations because "
            "version labels are reused and can drift from content "
            "(in-place edits). Always the canonical `sha256:` + 64 "
            "lowercase hex form; request schemas accept wider "
            "spellings and normalize to it; "
            "unset = explicit null."
        ),
    )


# ---------------------------------------------------------------------------
# Request models
# ---------------------------------------------------------------------------


#: The names an ingest honours inside ``metadata``. Six map straight to a
#: document field; ``date`` is the filename parser's spelling of
#: ``document_date``, and ``codes`` and ``tags`` both become tags. Anything
#: else is stored with no schema-enforced semantics.
#:
#: Declared here rather than at the service that reads it because two other
#: places need the same answer: the service maps these to document fields, and
#: ``IngestRequest`` subtracts them from its own field names to decide which
#: spellings inside ``metadata`` are a misplaced top-level argument. A second
#: copy is how the guard comes to refuse a key the ingest actually reads.
INGEST_METADATA_SPELLINGS: frozenset[str] = frozenset(
    {
        "title",
        "version_label",
        "project",
        "doc_type",
        "authority_scope",
        "document_date",
        "date",
        "codes",
        "tags",
    }
)


class IngestRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source: str | None = Field(
        default=None,
        description=(
            "Path or URI to the source artifact: a path relative to the "
            "vault's storage_root, or an absolute path naming a file on the "
            "caller's machine. An absolute path is read directly only where "
            "the caller and the server share a machine; where they do not, "
            "the call returns an upload recipe (`status: upload_required`) "
            "instead of ingesting, and is repeated with `transfer_token` once "
            "the recipe's byte leg has delivered the file. Supply exactly one "
            "of `source` or `transfer_token`."
        ),
    )
    transfer_token: str | None = Field(
        default=None,
        description=(
            "One-time token from a previously returned upload recipe, "
            "redeemed after the recipe's byte leg has delivered the file to "
            "the upload endpoint. The staged bytes run through the same "
            "pipeline as a path ingest. Supply exactly one of "
            "`transfer_token` or `source`; every other field is sent again on "
            "this completion call exactly as on the originating call. On a "
            "dry run the token is read but not spent."
        ),
    )
    sha256: Sha256Str | None = Field(
        default=None,
        description=(
            "SHA-256 digest of the file this call ingests, bare hex or "
            "`sha256:`-prefixed. When supplied, the call refuses a source with "
            "any other digest (`source_digest_mismatch`) before anything is "
            "retained. On a call that returns an upload recipe, each token is "
            "bound to this digest: the upload endpoint refuses any other bytes "
            "without spending the token, short of its refusal limit, so a "
            "token disclosed to anyone not already holding the exact file "
            "admits nothing."
        ),
    )
    source_type: SourceType | None = Field(
        default=None,
        description=(
            "Source artifact format. Determines which source adapter "
            "processes the artifact. Must be a source type with a "
            "registered adapter. Optional: when omitted, it is inferred "
            "from the extension of the source being ingested against the "
            "registered adapters' declared extensions -- for a "
            "`transfer_token` completion, the staged file, which carries "
            "the caller's own basename. An explicit value is never "
            "overridden, even where it disagrees with the extension. An "
            "omitted value whose extension no registered adapter claims is "
            "refused with `source_type_unresolved`."
        ),
    )
    config: dict | None = Field(
        default=None,
        description=(
            "Adapter overrides; shape depends on format. discovery_selection and "
            "discovery_facts mappings bound selection/parser work; unknown nested keys "
            "or values beyond hard maxima fail."
        ),
    )
    created_by: str | None = Field(
        default=None,
        description=(
            "Who is initiating ingestion, recorded as created_by. Where the "
            "request authenticated, the authenticated principal's stable key "
            "is recorded instead, and a differing value here is "
            "ignored and named in the response's warnings."
        ),
    )
    force: bool = Field(
        default=False,
        description=(
            "When true, bypasses duplicate content detection and re-runs the "
            "full pipeline on the existing document record (if one was "
            "delivered these bytes; detection also matches a retained copy, "
            "whose re-ingest is refused). Returns 200 "
            "(re-processed) instead of 201 (new). Use for pipeline failure "
            "recovery."
        ),
    )
    needs_review: bool = Field(
        default=False,
        description=(
            "When true, filename inference runs, parsed values populate fields the caller"
            " did not supply; hold in the metadata-review queue with "
            "metadata_confirmed=false in pending-metadata. False (default): skip filename"
            " inference; commit caller-authoritative metadata with "
            "metadata_confirmed=true. Bulk UIs needing human confirmation pass true; "
            "agents with prepared metadata keep false."
        ),
    )
    metadata: dict[str, str | list[str] | None] | None = Field(
        default=None,
        description=(
            "Caller-supplied metadata fields to merge into the document "
            "record at ingestion time. Callers are "
            "authoritative for metadata; SAGE applies values per-field with "
            "the precedence chain caller > filename parse (only when "
            "needs_review=true) > the reused record's own value (only on a "
            "force re-ingest that reuses a record) > chain inherit "
            "(predecessor's doc_type, "
            "project, authority_scope when predecessor_id is set "
            "and the caller omitted the field) > vault default (doc_type "
            "only, falls through to `misc`). A field whose value is null is "
            "treated exactly as an omitted field, so a null doc_type, project "
            "or authority_scope on a supersession still inherits the "
            "predecessor's value. A field name outside the recognized set is "
            "ignored rather than stored. An empty doc_type is refused "
            "(`invalid_doc_type`). Values are strings except tags and codes, "
            "each a list of strings or a comma-separated string; a list under "
            "any other key is refused at that key (`invalid_parameter`). On a "
            "forced re-ingest an empty one clears the caller's tags. `codes` "
            "sets the same field as `tags`, so metadata supplying both is "
            "refused at `metadata.tags`."
        ),
    )
    predecessor_id: DocumentIdStr | None = Field(
        default=None,
        description=(
            "When provided, the ingested document is treated as a new "
            "version that supersedes the named predecessor. After successful "
            "ingestion, SAGE applies the `supersede` lifecycle transition on "
            "the predecessor: creates a `supersedes` edge from the new "
            "document to the predecessor and moves the predecessor to the "
            "state the vault's transition table lands `supersede` in "
            "(`archived` in the create-vault scaffold). "
            "Before retention, SAGE checks existence and transition eligibility "
            "(404/409). Any `supersede` rule from a document state into `relocated`, "
            "even for another type, blocks this request (409 `reserved_transition`). "
            "The later content hash comparison rejects identical content (409)."
        ),
    )
    expected_head_version: str | None = Field(
        default=None,
        description=(
            "Optimistic-concurrency token on the chain head named by "
            "`predecessor_id`: its `version_token` from a prior read, which "
            "pipeline work does not advance. When supplied, it is verified "
            "against the predecessor's current version inside the "
            "per-predecessor lock: at supersede time for a new document, and "
            "once before the document update on a forced re-ingest that reuses "
            "one. A mismatch is refused with "
            "a `stale_chain_head` 409 carrying the id and version of the chain's "
            "current head: the predecessor itself when only it has changed, its latest "
            "successor when it has been superseded. "
            "When omitted, the supersede proceeds without a version check. "
            "Requires `predecessor_id`; supplied on a fresh-chain "
            "ingest it returns 400 "
            "`expected_head_version_requires_predecessor`."
        ),
    )
    tier3_metadata: dict | None = Field(
        default=None,
        description=(
            "Caller-authoritative tier-3 typed metadata. Validated against the "
            "doc_type's `metadata_schema` in vault config "
            "(`document_types.{doc_type}.metadata_schema`); a doc_type with no "
            "schema refuses it (400 `tier3_schema_violation`). A field declared "
            "`format: date` takes a full RFC 3339 date, and one declared "
            "`format: date-time` an RFC 3339 date-time with a timezone. "
            "Bare-dict form: the object is the document's whole tier-3 "
            "metadata, whereas `update_metadata` takes a `set`/`unset` "
            "ops-object. Omitted on a forced re-ingest, the stored value stands "
            "and filename fields fill only gaps, if they fit; a doc_type change "
            "the result breaks is refused (`tier3_schema_violation`)."
        ),
    )
    relocated_from: RelocationPointer | None = Field(
        default=None,
        description=(
            "Where this document was before it relocated into this vault. "
            "Supplied on the destination half of a relocation, which is "
            "written first so an interrupted move leaves its evidence on "
            "the document a reader is most likely to hold. Persisted "
            "verbatim and never followed. Omit it for an ordinary ingest."
        ),
    )
    document_id: DocumentIdStr | None = Field(
        default=None,
        description=(
            "Pins the force-reingest target. Force-reingest keys the record "
            "to reuse by content hash alone; when the incoming file is "
            "byte-identical to an existing document stored at a different "
            "source_path, the hash match may be an unrelated document. To "
            "protect that document's identity, a different-path collision is "
            "rejected with 409 `force_reingest_path_mismatch` unless this "
            "field names the record the caller intends to overwrite. "
            "Where several documents were delivered these bytes, this field "
            "selects any one of them, not only the one a duplicate refusal "
            "would name. A value naming a document that does not carry the "
            "delivered content hash, or no document at all, is rejected with "
            "409 `force_reingest_pin_mismatch`; one holding it only as its "
            "copy, with 409 `force_reingest_retained_copy`. Consulted only "
            "when `force=true`; ignored otherwise."
        ),
    )
    agent: AgentNameStr | None = Field(
        default=None,
        description=AGENT_ARGUMENT_DESCRIPTION,
    )
    dry_run: bool = Field(
        default=False,
        description=(
            "Dry run reports what this call would do and persists nothing, returning "
            "`IngestPreview` rather than a document. Validate without reading the source "
            "into the vault: no import retention, projection, indexing, abstraction or "
            "record. `IngestPreview` carries dry_run=true, resolved doc_type, delivered "
            "content hash, duplicate verdict, would-supersede verdict and full declared "
            "requirements. Because nothing is projected, an adapter-extracted "
            "`tier3_metadata` cannot be evaluated; `tier3_validated` is false when the "
            "caller supplied none, and a real run may refuse. If upload is needed, return"
            " `UploadRecipe` after byte-independent validators; its leg names them in "
            "`dry_run_validated`."
        ),
    )

    @model_validator(mode="before")
    @classmethod
    def _reject_top_level_fields_inside_metadata(cls, data: Any) -> Any:
        """Refuse a name the request declares that was spelled inside ``metadata``.

        ``metadata`` carries the document's own descriptive fields. A name the
        request itself declares is not one of them, and the two are easy to
        confuse: ``tier3_metadata`` is required at the top level here and
        inside ``filters`` on retrieval, so a caller who has just written one
        has every reason to try the other spelling.

        Checked on the key's presence rather than its value, because the
        damaging case is the one that validates. ``metadata`` values are
        declared as ``str | list[str] | None``, so a mapping already fails --
        as a complaint about the value's type, naming neither the right
        position nor the right shape. A string passes, is ignored as a name
        the ingest does not read, and leaves the argument it was meant for
        unset, all without a word:
        the caller sees a successful ingest whose typed field is absent.

        ``mode="before"`` is load-bearing: the ``mode="after"`` validator
        below never runs on the mapping case, which fails field validation
        first. The ``PydanticCustomError`` indirection is the one the
        ``legacy_form`` guard documents -- ``sage.models`` cannot import
        ``sage.api.errors`` under the leaf-layer contract, so the envelope is
        rebuilt from ``ctx`` in ``translate_validation_error``.
        """
        if not isinstance(data, dict):
            return data
        metadata = data.get("metadata")
        if not isinstance(metadata, dict):
            return data
        top_level_only = [
            name for name in cls.model_fields if name not in INGEST_METADATA_SPELLINGS
        ]
        misplaced = [name for name in top_level_only if name in metadata]
        if misplaced:
            raise PydanticCustomError(
                "misplaced_top_level_field",
                (
                    "{joined} must be passed as a top-level argument, not nested "
                    "under `metadata`. Use: {example}"
                ),
                {
                    "joined": ", ".join(misplaced),
                    "fields": misplaced,
                    "recognized": top_level_only,
                    "example": ", ".join(f"{name}=..." for name in misplaced),
                },
            )
        return data

    @model_validator(mode="after")
    def _validate_metadata_dates(self) -> "IngestRequest":
        if self.metadata is None:
            return self
        for key in ("document_date", "date"):
            value = self.metadata.get(key)
            if isinstance(value, str):
                _validate_document_date(value)
        return self

    @model_validator(mode="after")
    def _refuse_list_under_a_single_valued_key(self) -> "IngestRequest":
        """Refuse a list under any ``metadata`` key but ``tags`` and ``codes``.

        The value type is shared by every key, so the field alone admits a list
        anywhere. Raised as a ``PydanticCustomError`` for the reason the
        codes-and-tags refusal gives.
        """
        for key, value in (self.metadata or {}).items():
            if isinstance(value, list) and key not in ("tags", "codes"):
                raise PydanticCustomError(
                    "metadata_field_not_a_list",
                    "only tags and codes take a list",
                    {"parameter": f"metadata.{key}", "value": value},
                )
        return self

    @model_validator(mode="after")
    def _refuse_codes_and_tags_together(self) -> "IngestRequest":
        """Refuse metadata supplying both ``codes`` and ``tags``.

        Both write the document's tags, so metadata carrying both leaves
        which one stands to the order the mapping happens to be walked in.
        The batch surfaces refuse the same pair at their own boundaries; this
        is the single-document boundary's, so a caller meets one rule
        wherever it supplies the pair rather than a refusal on one surface
        and a coin toss on another.

        Raised as a ``PydanticCustomError`` carrying the location in ``ctx``:
        the models layer cannot import the error classes (leaf-layer
        contract), so the request-boundary translator rebuilds the
        ``invalid_parameter`` envelope from it on both transports.
        """
        if self.metadata and self.metadata.get("codes") and self.metadata.get("tags"):
            raise PydanticCustomError(
                "codes_and_tags_conflict",
                "codes and tags both set the document's tags; supply one, not both",
                {"parameter": "metadata.tags", "value": self.metadata.get("tags")},
            )
        return self


class ParseFilenameRequest(BaseModel):
    """Inputs for the side-effect-free filename parser endpoint.

    Carries the bare filename (basename, not a full path) and the
    source_type under whose vault configuration the parse should run.
    """

    model_config = ConfigDict(extra="forbid")

    filename: str = Field(
        description=(
            "Filename to parse. Should be the basename of the source file; "
            "the parser does not consume directory components."
        )
    )
    source_type: SourceType = Field(
        description=(
            "Source artifact format whose filename_extraction "
            "configuration governs the parse. Must be a source type "
            "with a registered adapter."
        )
    )


#: Description of ``read_meta`` on a response computed under one vault's
#: configuration, which the answering service stamps (CAS-ADR-055).
_STAMPED_READ_META_DESCRIPTION = (
    "Self-describing read markers (CAS-ADR-039), carrying the build that "
    "answered and the fingerprint of the vault configuration the answer was "
    "computed under (CAS-ADR-055)."
)


class ReadMeta(BaseModel):
    """Self-describing markers for a SAGE read response (CAS-ADR-039).

    Nested as ``read_meta`` on every read-path response model so a caller
    can tell a delivered success apart from a transport-truncated fragment,
    and a thin/empty body apart from a populated one, without inferring
    either from body content. The same carrier rides the error envelope
    with ``success=False``.
    """

    success: bool = Field(
        description=(
            "True on a delivered success response; the complete sub-object's "
            "presence distinguishes a real response from a transport-truncated "
            "fragment."
        )
    )
    body_present: bool = Field(description="Whether a content body is present.")
    body_length: int | None = Field(
        default=None,
        description=(
            "Body length when present; null for write-to-path delivery or no-body responses."
        ),
    )
    projection_status: Literal["current", "stale"] | None = Field(
        default=None,
        description=(
            "Freshness of the projection on a projection read: 'current' when "
            "the stored projection is up to date with the source, 'stale' when "
            "the source was modified after the projection last ran (an "
            "administrative deficit, not a thin document). Null where the "
            "response is not a projection read."
        ),
    )
    projection_recovery: str | None = Field(
        default=None,
        description=(
            "Name of the tool that recomputes a stale projection "
            "(recompute_abstract). Populated only when projection_status is "
            "'stale'; null otherwise. Gives a caller an actionable recovery "
            "pointer without a second probing round-trip."
        ),
    )
    server_build: str = Field(
        default_factory=lambda: VERSION_WITH_BUILD,
        description=(
            "Release version and build identity of the SAGE server that produced "
            "this response, in the form the MCP initialize handshake advertises as "
            "serverInfo.version (for example 2.5.31+d0026c6). A value different "
            "from one recorded earlier means the server now runs different code. "
            "It does not refresh tool schemas a client cached at session start; "
            "re-reading those remains the client's job."
        ),
    )
    vault_config_fingerprint: Sha256Str | None = Field(
        default=None,
        description=(
            "Fingerprint (sha256:<hex>) of the effective vault configuration the "
            "response was computed under: every section, with defaults filled in. "
            "It moves whenever a configured rule moves -- lifecycle transitions, "
            "dependency-satisfying states, document types -- and is unchanged by a "
            "write that leaves the configuration as it was. Engine defaults that "
            "live in code are covered by server_build, so compare both. Omitted "
            "where the response was not computed under a vault's configuration, as "
            "on the error envelope. Like server_build, it signals a change and "
            "does not refresh client-cached tool schemas."
        ),
    )

    @classmethod
    def bodiless(cls, vault_config_fingerprint: str | None = None) -> "ReadMeta":
        """Markers for a successful answer that delivers no document body.

        Server-built, never from caller input. With a fingerprint the answer
        was computed under that vault configuration; without one it spans
        vaults and names the build alone (CAS-ADR-055).
        """
        meta = cls(success=True, body_present=False)
        return meta if vault_config_fingerprint is None else meta.stamped(vault_config_fingerprint)

    def stamped(self, vault_config_fingerprint: str) -> "ReadMeta":
        """Return a copy naming the vault configuration the answer was computed under.

        The build half of the stamp is a process constant and arrives by
        default; the fingerprint is per vault, so the service that answered
        supplies it from its own configuration (CAS-ADR-055). Built through
        validation rather than ``model_copy``, so the field's shape constraint
        holds on this path too.
        """
        return type(self).model_validate(
            {**self.model_dump(), "vault_config_fingerprint": vault_config_fingerprint}
        )

    @classmethod
    def projection_freshness(
        cls, doc: "Document"
    ) -> tuple[Literal["current", "stale"], str | None]:
        """Derive the projection-freshness status and recovery pointer for a document.

        A projection is ``stale`` only on positive evidence: both the source
        modification time and the projection time are known and the source was
        modified strictly after the projection last ran. Otherwise the read
        reports ``current`` -- incomplete timestamps (non-file sources, or a
        projection time that is not recorded) must not raise a false stale
        signal that would nag a caller to recompute unnecessarily.

        Returns the status and, for a stale projection, the name of the tool
        (``recompute_abstract``) that recomputes it; the recovery pointer is
        ``None`` for a current projection.
        """
        if (
            doc.source_modified_at is not None
            and doc.projected_at is not None
            and doc.source_modified_at > doc.projected_at
        ):
            return "stale", "recompute_abstract"
        return "current", None


class ParseFilenameResponse(BaseModel):
    """Metadata fields extracted from the supplied filename.

    All fields are nullable; a field is null when the parser could not
    extract it (no pattern configured, pattern did not match, or the
    captured segment was empty). No document is created and vault state
    is unchanged.
    """

    title: str | None = Field(
        default=None,
        description="Title segment extracted from the filename; null when no title was captured.",
    )
    project: str | None = Field(
        default=None,
        description=(
            "Project code extracted from the filename via "
            "project_identifier; null when none captured."
        ),
    )
    version_label: str | None = Field(
        default=None,
        description="Version label extracted from the filename; null when none captured.",
    )
    document_date: DocumentDateStr = Field(
        default=None, description="ISO-8601 date string when extractable."
    )
    doc_type: str | None = Field(
        default=None,
        description=(
            "Resolved doc_type after applying the vault's "
            "keyword_to_doc_type and code_to_doc_type maps over the parsed "
            "segments. Null when no mapping fires."
        ),
    )
    codes: list[str] | None = Field(
        default=None,
        description=(
            "Code segments extracted from the filename via "
            "known_code_patterns or the configured filename pattern. Null "
            "when the parser has no pattern; empty list when the pattern "
            "ran but matched no codes."
        ),
    )
    read_meta: ReadMeta = Field(
        default_factory=ReadMeta.bodiless,
        description=_STAMPED_READ_META_DESCRIPTION,
    )


_RESPONSE_WARNINGS_DESCRIPTION = (
    "Caller-facing warnings about this response, such as a deprecated field it "
    "carries; absent when there are none."
)


class DocumentWithContent(Document):
    """Document record optionally accompanied by file-delivery information.

    Field population depends on the `get_document` request mode:
    - Default request: all extra fields are None (base Document shape).
    - `include_content=true` (BH-117): `content` (base64 bytes) and
      `content_size` are populated.
    - `write_to_path=<path>` (BH-125): `written_to`, `content_size`, and
      `content_hash` are populated; `content` is None.
    """

    content: str | None = Field(
        default=None,
        description=(
            "Base64-encoded bytes of the vault-local source file at "
            "`storage_root/source_path`, whatever `body_form` reports: a "
            "`text` source is base64 too. Present only when the request "
            "specified `include_content=true`. Decodes to the exact "
            "bytes of the authoritative file."
        ),
    )
    content_size: int | None = Field(
        default=None,
        description=(
            "Byte count of the vault-local source file. Populated when "
            "the request specified `include_content=true` or "
            "`write_to_path`."
        ),
    )
    content_hash: Sha256Str | None = Field(
        default=None,
        description=(
            "SHA-256 of the delivered bytes, which are the retained copy: "
            "compare it with `stored_content_hash` (if null, "
            "`source_content_hash`). Audit later Office rewrites with "
            "hash checking enabled. Populated only when the request specified "
            "`write_to_path`, for caller-side verification of the written file."
        ),
    )
    written_to: str | None = Field(
        default=None,
        description=(
            "Absolute path where SAGE wrote the source file bytes. "
            "Populated only when the request specified `write_to_path`. "
            "Equals the caller-supplied value."
        ),
    )
    warnings: list[str] | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description=_RESPONSE_WARNINGS_DESCRIPTION,
    )
    read_meta: ReadMeta = Field(
        default_factory=ReadMeta.bodiless,
        description=(
            "Self-describing read markers (CAS-ADR-039). The service overwrites "
            "the default to reflect the delivered content state."
        ),
    )
    body_form: Literal["text", "binary", "media"] | None = Field(
        default=None,
        description=(
            "Form of the document's source body (CAS-ADR-039): `text` for a "
            "source whose bytes are scannable text, `binary` for a "
            "binary-container source (`.docx`, `.pptx`, `.pdf`, `.xlsx`) whose "
            "bytes "
            "are a zipped or streamed package, `media` for an `image`, `audio` "
            "or `video` recording whose bytes are its content and are "
            "delivered with its `media_type`. Stamped on every `get_document` "
            "response so a caller never has to infer the form from the bytes; "
            "`include_content=true` against a binary-container source is "
            "refused with `binary_content_refused` (400), directing the caller "
            "to `read_projection` for the extracted text or `write_to_path` "
            "for the retained source bytes. Null only on responses that carry no source "
            "form (e.g. an error envelope). It describes the source, not the "
            "response: `content`, when present, is base64 for every source, a "
            "`text` source included."
        ),
    )
    media_type: str | None = Field(
        default=None,
        description=(
            "Media type of a `media` body (CAS-ADR-039): the recording's declared "
            "type from `media_properties`, else the one its stored filename "
            "implies, else `application/octet-stream`. Null for every other "
            "body form."
        ),
    )


class SetLifecycleRequest(BaseModel):
    action: str = Field(
        description=(
            "Lifecycle transition action. The action vocabulary is "
            "vault-config-defined; see `lifecycle.transitions` in the vault "
            "config for the authoritative list. Examples seen in practice: "
            "`supersede`, `complete`, `archive`, `reactivate` (cas vault) "
            "plus `file` (example_vault vault). Neither vault defines "
            "`activate`; the action for `archived → active` is `reactivate`."
        )
    )
    successor_id: DocumentIdStr | None = Field(
        default=None,
        description=(
            "Document ID of the replacement version. Required when "
            '`action="supersede"`; forbidden for all other actions, which '
            "refuse with 400 `unexpected_successor_id`. SAGE creates a "
            "`supersedes` edge from the new version to this document "
            "atomically with the lifecycle transition. The successor "
            "document must already exist and be active; this operation "
            "does not create it."
        ),
    )
    dry_run: bool = Field(
        default=False,
        description=(
            "When true, run all validators and compute "
            "the would-be projection of the post-transition state, but "
            "do NOT persist. The response carries the would-be "
            "`document`, `dry_run=true`, and a `changes` block "
            "with a single `lifecycle_status` entry when the action "
            "changes state; for `supersede`, the would-be `created_edge` "
            "is also populated with the nil-UUID sentinel id "
            "`00000000-0000-0000-0000-000000000000` so a caller that "
            "mistakes it for a real edge id fails loudly on lookup "
            "(not duplicated in `changes`). The per-document lock is "
            "still acquired so the preview is consistent with "
            "concurrent mutations."
        ),
    )
    relocated_to: RelocationPointer | None = Field(
        default=None,
        description=(
            "Where the document is going. Required when "
            '`action="relocate"`, which refuses with 400 '
            "`missing_relocated_to` without it; forbidden for all other "
            "actions, which refuse with 400 `unexpected_relocated_to`. "
            "SAGE writes it onto the document in the same statement that "
            "moves the lifecycle state, so a relocated document always "
            "names where it went."
        ),
    )


class SetLifecycleResponse(BaseModel):
    """Returned after a successful lifecycle transition.

    Includes the updated document record and optional warnings (e.g.,
    when the ingestion pipeline is still in progress).
    """

    document: Document = Field(description="The document with its updated lifecycle state.")
    warnings: list[str] | None = Field(
        default=None,
        description=(
            "Advisory messages about non-blocking concerns. Present when the "
            "document's pipeline_status is non-terminal at the time of the "
            "lifecycle transition, or when the transition was stored but the "
            "document's search index was not updated, naming the document and "
            "the repair. Absent or empty when there are no warnings."
        ),
    )
    dry_run: bool = Field(
        default=False,
        description=(
            "True when the request set `dry_run=true`; in that "
            "case no state was written and `document` carries the "
            "would-be projection of the post-transition state without "
            "the persisted `updated_at` advance."
        ),
    )
    changes: list[FieldChange] | None = Field(
        default=None,
        description=(
            "Field-level deltas the transition would persist on a "
            "real run. Populated only when `dry_run=true`; null on "
            "real-run responses. For lifecycle transitions, contains a "
            "single entry for `lifecycle_status` when the action changes "
            "state. The would-be `supersedes` edge surfaces in "
            "`created_edge` and is NOT duplicated in `changes` (edge "
            "mutations are a separate concept from field-level deltas)."
        ),
    )
    created_edge: Edge | None = Field(
        default=None,
        description=(
            "Populated only when `action=supersede`. On a real "
            "run, this is the `supersedes` edge that was created "
            "atomically with the lifecycle flip. On a dry-run, this is "
            "the would-be edge with the nil-UUID sentinel `id` "
            "`00000000-0000-0000-0000-000000000000`; the real `id` is "
            "non-deterministic and assigned at commit time."
        ),
    )


@dataclass(frozen=True)
class AliasOf:
    """Field marker: this field is an accepted alias of ``canonical``.

    The declaration a refusal reads to report the alias beside the canonical
    name, rather than listing the two as though they were different fields.
    Carried as ``Annotated`` metadata, so it renders nothing in a published
    schema.
    """

    canonical: str


@dataclass(frozen=True)
class Sets:
    """Field marker: this field is how the operation changes ``attribute``.

    Declared where a document attribute is set through a field of another
    name -- a lifecycle state through a transition ``action`` -- so a refusal
    elsewhere can point a caller who named the attribute at the field that
    sets it. Carried as ``Annotated`` metadata, so it renders nothing in a
    published schema.
    """

    attribute: str


def field_aliases(model: type[BaseModel]) -> dict[str, str]:
    """Map each alias field ``model`` declares to its canonical field name."""
    return {
        name: marker.canonical
        for name, info in model.model_fields.items()
        for marker in info.metadata
        if isinstance(marker, AliasOf)
    }


def canonical_fields(model: type[BaseModel]) -> list[str]:
    """The fields ``model`` declares, less those declared as aliases of another."""
    aliases = field_aliases(model)
    return [name for name in model.model_fields if name not in aliases]


def field_sets(model: type[BaseModel]) -> dict[str, str]:
    """Map each attribute a field of ``model`` declares it sets to that field's name."""
    return {
        marker.attribute: name
        for name, info in model.model_fields.items()
        for marker in info.metadata
        if isinstance(marker, Sets)
    }


class BulkLifecycleItem(BaseModel):
    """One lifecycle transition request inside a bulk batch.

    Mirrors ``SetLifecycleRequest`` plus the ``document_id`` carried in
    the request body (since the bulk endpoint does not address documents
    via the URL path).
    """

    model_config = ConfigDict(extra="forbid")

    document_id: DocumentIdStr | None = Field(
        default=None,
        description=(
            "Target document id for this item. Accepts `doc_id` as a "
            "back-compatible alias; supply exactly one of `document_id` or "
            "`doc_id` per item."
        ),
    )
    doc_id: Annotated[DocumentIdStr | None, AliasOf("document_id")] = Field(
        default=None,
        description=(
            "Back-compatible alias for the per-item `document_id`; supply "
            "exactly one of `document_id` or `doc_id` per item."
        ),
    )
    action: Annotated[str, Sets("lifecycle_status")] = Field(
        description="Lifecycle transition action, from the vault's configured vocabulary."
    )
    successor_id: DocumentIdStr | None = Field(
        default=None,
        description=(
            "Document id of the replacement version. Required when "
            '`action="supersede"`; forbidden for all other actions, which refuse with '
            "400 `unexpected_successor_id`. SAGE creates a `supersedes` edge from the "
            "new version to this document atomically with the lifecycle transition. "
            "The successor document must already exist and be active; this operation "
            "does not create it."
        ),
    )
    relocated_to: RelocationPointer | None = Field(
        default=None,
        description=(
            "Where the document is going. Required when "
            '`action="relocate"`, which refuses with 400 '
            "`missing_relocated_to` without it; forbidden for all other "
            "actions, which refuse with 400 `unexpected_relocated_to`. "
            "SAGE writes it onto the document in the same statement that "
            "moves the lifecycle state, so a relocated document always "
            "names where it went."
        ),
    )


class BulkLifecycleRequest(BaseModel):
    """Request body for the bulk lifecycle endpoint.

    Carries an ordered list of per-item lifecycle requests. The list may
    be empty; the response then has an empty ``results`` array.
    """

    model_config = ConfigDict(extra="forbid")

    items: list[BulkLifecycleItem] = Field(
        description=(
            "Items processed in order. A failed item does not roll back "
            "earlier-or-later successful items."
        ),
    )
    response_mode: ResponseMode | None = Field(
        default=None,
        description=(
            'Payload depth: "full" returns the complete `document`, with '
            '`semantic_abstract`; "light" omits `document`, retaining identity + status +'
            " warnings + error within the MCP budget. Failure entries retain full "
            "structured errors in either mode. Unset: more than 5 items defaults to "
            '"light", otherwise "full".'
        ),
    )
    agent: AgentNameStr | None = Field(
        default=None,
        description=AGENT_ARGUMENT_DESCRIPTION,
    )
    dry_run: bool = Field(
        default=False,
        description=(
            "Dry-run validates every item and computes would-be post-state; `changes` "
            "carries a single `lifecycle_status` delta on state-changing transitions, "
            "including under `response_mode=light`. No writes or per-item override. Each "
            "item sees committed state at batch start, never earlier previews; dry-run "
            "sequentially dependent items separately for accuracy."
        ),
    )


class BulkLifecycleItemResult(BaseModel):
    """Outcome record for a single item inside a bulk lifecycle response."""

    document_id: DocumentIdStr | None = Field(
        default=None,
        description=(
            "The target document id from the corresponding request item. "
            "Null only when the item supplied neither `document_id` nor "
            "`doc_id` (a `missing_document_identifier` error)."
        ),
    )
    status: Literal["success", "error"] = Field(
        description=(
            "`success` if the per-item transition committed; `error` if "
            "the item raised an error and the batch continued with "
            "the next item."
        )
    )
    document: Document | None = Field(
        default=None,
        description=(
            "The updated document record when `status=success`. Absent on "
            "error entries. Also absent on success entries when the "
            "request's `response_mode=light`."
        ),
    )
    warnings: list[str] | None = Field(
        default=None,
        description=(
            "Same advisory shape as `SetLifecycleResponse.warnings`; "
            "present on success entries when the underlying transition "
            "emits warnings."
        ),
    )
    error: dict | None = Field(
        default=None,
        description=(
            "Error envelope when `status=error`. Shape matches the MCP "
            "`error_response` envelope: `{error: <code>, message: <text>, "
            "detail: <dict>}` where `detail` is present iff the "
            "underlying error carries one."
        ),
    )
    changes: list[FieldChange] | None = Field(
        default=None,
        description=(
            "Field-level deltas the per-item transition would "
            "persist on a real run. Populated only when the envelope's "
            "`dry_run=true` and the per-item transition succeeds; null "
            "on real-run responses, error entries, and no-op transitions. "
            "Preserved under `response_mode=light` (it's small and is the "
            "most useful summary for dry-run callers)."
        ),
    )
    created_edge: Edge | None = Field(
        default=None,
        description=(
            "The atomic supersedes edge produced by the per-item "
            "transition, populated only for `action=supersede` items. "
            "Carries the real edge id on a successful real run and the "
            "nil-UUID sentinel id on a successful dry-run. Null on error "
            "entries and on every non-supersede action. Preserved under "
            "`response_mode=light` (small; the only signal supersede "
            "callers have for the edge's wire shape)."
        ),
    )


class BulkLifecycleResponse(BaseModel):
    """Response body for the bulk lifecycle endpoint.

    Carries per-item outcomes plus aggregate counts. Aggregate counts are
    redundant with iterating ``results`` and exist for caller ergonomics.
    """

    results: list[BulkLifecycleItemResult] = Field(
        description="Per-item outcomes in request order."
    )
    success_count: int = Field(
        ge=0,
        description="Number of items with `status=success`.",
    )
    error_count: int = Field(
        ge=0,
        description="Number of items with `status=error`.",
    )
    total: int = Field(
        ge=0,
        description="Total items processed; equals `len(results)`.",
    )
    dry_run: bool = Field(
        default=False,
        description=(
            "True when the request set `dry_run=true`. Every "
            "per-item result reflects the dry-run path: success items "
            "carry the would-be projection of the post-transition "
            "document (subject to `response_mode`) and a `changes` block "
            " enumerating field-level deltas, and no state was "
            "written."
        ),
    )


class ListFieldPatch(BaseModel):
    """Patch operations on a list-valued metadata field (CAS-ADR-038
    Primitive A).

    Generic ops-object: ``{add: [...], remove: [...]}``. Either list may
    be omitted but at least one must be present and non-empty.
    Strict-conflict semantics are enforced at the service layer (add of
    an already-present value and remove of an absent value both raise
    400). The model validators here enforce shape-level invariants that
    don't require knowing the stored state: at least one non-empty
    operation must be present, ``add`` and ``remove`` must be disjoint,
    and neither list may contain internal duplicates.

    The model is field-name-agnostic — the service-layer applier carries
    the field name through to the error envelope so codes like
    ``tags_add_conflict`` derive from the field rather than the patch
    type.
    """

    model_config = {"extra": "forbid"}

    add: list[_JsonbTextStr] | None = Field(
        default=None,
        description=("Values to add. None may already be present on the field."),
    )
    remove: list[str] | None = Field(
        default=None,
        description=("Values to remove. All must currently be present on the field."),
    )

    @model_validator(mode="after")
    def _validate(self) -> "ListFieldPatch":
        if not self.add and not self.remove:
            raise ValueError(
                "list-field patch carries no actionable operation; "
                "supply non-empty 'add' and/or 'remove'"
            )
        if self.add is not None and len(self.add) != len(set(self.add)):
            seen: set[str] = set()
            dups = [t for t in self.add if t in seen or seen.add(t)]  # type: ignore[func-returns-value]
            raise ValueError(f"list-field add contains duplicates: {sorted(set(dups))!r}")
        if self.remove is not None and len(self.remove) != len(set(self.remove)):
            seen2: set[str] = set()
            dups2 = [t for t in self.remove if t in seen2 or seen2.add(t)]  # type: ignore[func-returns-value]
            raise ValueError(f"list-field remove contains duplicates: {sorted(set(dups2))!r}")
        if self.add and self.remove:
            overlap = set(self.add) & set(self.remove)
            if overlap:
                raise ValueError(
                    f"list-field add and remove must be disjoint; overlap: {sorted(overlap)!r}"
                )
        return self


class Tier3Patch(BaseModel):
    """Patch operations on a document's tier3_metadata dict.

    `set` keys overwrite existing values without error -- the verb is
    literal (assert this post-state value). `unset` keys must currently
    be present (strict-conflict at the service layer). `set` and `unset`
    keys must be disjoint. The merged result is validated against the
    resolved doc_type's metadata_schema after the patch is applied
    in memory.
    """

    model_config = {"extra": "forbid"}

    set: _JsonbObject | None = Field(
        default=None,
        description=("Key-value pairs to set. Overwrites existing keys."),
    )
    unset: list[str] | None = Field(
        default=None,
        description=("Keys to remove. All must currently be present."),
    )

    @model_validator(mode="after")
    def _validate(self) -> "Tier3Patch":
        if not self.set and not self.unset:
            raise ValueError(
                "tier3_metadata patch carries no actionable operation; "
                "supply non-empty 'set' and/or 'unset'"
            )
        if self.unset is not None and len(self.unset) != len(set(self.unset)):
            seen: set[str] = set()
            dups = [k for k in self.unset if k in seen or seen.add(k)]  # type: ignore[func-returns-value]
            raise ValueError(f"tier3_metadata.unset contains duplicates: {sorted(set(dups))!r}")
        if self.set and self.unset:
            overlap = set(self.set) & set(self.unset)
            if overlap:
                raise ValueError(
                    f"tier3_metadata.set and unset must be disjoint; overlap: {sorted(overlap)!r}"
                )
        return self


class UpdateMetadataRequest(BaseModel):
    """Partial update of mutable document metadata.

    Only fields present in the request are modified. Scalar fields use
    set-or-omit semantics. List-valued metadata fields (today: ``tags``)
    take a ``ListFieldPatch`` ops-object; ``tier3_metadata`` takes a
    ``Tier3Patch`` ops-object. The bare-list / bare-dict forms are no
    longer accepted. See CAS-ADR-028 for the ingest-vs-update shape
    asymmetry rationale and CAS-ADR-038 for the concurrency-safety
    contract behind the ops-object form.
    """

    model_config = {"extra": "forbid"}

    title: str | None = Field(
        default=None, description="New human-readable title; omit to leave unchanged."
    )
    version_label: str | None = Field(
        default=None, description="New caller-supplied version label; omit to leave unchanged."
    )
    project: str | None = Field(
        default=None, description="New project scope for the document; omit to leave unchanged."
    )
    tags: ListFieldPatch | None = Field(
        default=None,
        description=(
            "Patch operations on the tag set: {add?: list[str], remove?: list[str]}. "
            "At least one key required. Strict-conflict on add-present / "
            "remove-absent. See ListFieldPatch."
        ),
    )
    doc_type: str | None = Field(
        default=None,
        description="Must be a valid value in the vault's document_types configuration.",
    )
    authority_scope: str | None = Field(
        default=None,
        description=(
            "New authority scope (read-classification scope used by "
            "access-control filtering); omit to leave unchanged."
        ),
    )
    document_date: DocumentDateStr = Field(
        default=None,
        description=(
            "Document calendar date (YYYY-MM-DD). Editable to correct "
            "fallback-derived dates that misattributed across UTC midnight."
        ),
    )
    tier3_metadata: Tier3Patch | None = Field(
        default=None,
        description=(
            "Patch operations on tier3_metadata: {set?: dict, unset?: list[str]}. "
            "At least one key required. `set` overwrites existing keys "
            "(verb is literal); `unset` keys must currently be present "
            "(else 400 tier3_unset_conflict). The merged result is validated "
            "against the resolved doc_type's metadata_schema. See Tier3Patch."
        ),
    )
    expected_version: str | None = Field(
        default=None,
        description=(
            "Optimistic-concurrency token (CAS-ADR-038 Primitive B): the "
            "document's `version_token` from a prior read, which pipeline work "
            "does not advance. When supplied, it is verified against the "
            "document's current version inside the per-document lock at write "
            "time; a mismatch is refused with a `stale_read` 409 carrying the "
            "current version. When omitted (the default), the write is "
            "last-writer-wins."
        ),
    )
    dry_run: bool = Field(
        default=False,
        description=(
            "When true, run all validators and compute "
            "the would-be projection of the post-patch state, but do NOT "
            "persist. The response carries the would-be `document`, "
            "`dry_run=true`, and a `changes` block enumerating "
            "field-level deltas (scalar fields by bare name; tier3 keys "
            "as dotted paths; tags as full before/after lists); no "
            "chunk-store sync, no `metadata_confirmed` flip, no "
            "`updated_at` advance. The per-document lock is still "
            "acquired so the preview is consistent with concurrent "
            "mutations."
        ),
    )

    @model_validator(mode="before")
    @classmethod
    def _reject_legacy_metadata_patch_forms(cls, data: Any) -> Any:
        """Surface the structured ``legacy_form`` envelope on the FastAPI transport.

        Without this guard, a caller passing the deprecated bare-list
        ``tags`` or bare-dict ``tier3_metadata`` shape would hit
        ``ListFieldPatch`` / ``Tier3Patch`` field validation and surface
        FastAPI's generic 422 envelope instead of the structured
        ``LegacyFormError`` envelope (CAS-ADR-028 ops-object patch
        grammar). Raising ``PydanticCustomError(type='legacy_form')``
        before field validation puts a recognisable type on Pydantic's
        ``ValidationError``; ``sage.api.errors.translate_validation_error``
        recognises that type, reconstructs ``LegacyFormError`` from the
        embedded ``ctx``, and the registered ``SAGEError`` handler
        emits the 400 envelope. The indirection exists because the
        ``sage.models`` layer cannot import ``sage.api.errors``
        directly under the import-linter "Models are a leaf layer"
        contract; the same pattern is already used for
        ``mode_parameter_mismatch`` on ``DiscoverRequest``.
        """
        if isinstance(data, dict):
            for field in ("tags", "tier3_metadata"):
                details = detect_legacy_form(field, data.get(field))
                if details is not None:
                    raise PydanticCustomError(
                        "legacy_form",
                        (
                            "{field} no longer accepts the {received_type} form. "
                            "Use the ops object: {example}"
                        ),
                        {
                            "field": details.field,
                            "received_type": details.received_type,
                            "example": details.example,
                        },
                    )
        return data


class BulkMetadataItem(BaseModel):
    """One metadata patch request inside a bulk batch.

    Mirrors `UpdateMetadataRequest` plus the `document_id` carried in the
    request body (since the bulk endpoint does not address documents via
    the URL path).
    """

    model_config = {"extra": "forbid"}

    document_id: DocumentIdStr | None = Field(
        default=None,
        description=(
            "Target document id for this item. Accepts `doc_id` as a "
            "back-compatible alias; supply exactly one of `document_id` or "
            "`doc_id` per item."
        ),
    )
    doc_id: Annotated[DocumentIdStr | None, AliasOf("document_id")] = Field(
        default=None,
        description=(
            "Back-compatible alias for the per-item `document_id`; supply "
            "exactly one of `document_id` or `doc_id` per item."
        ),
    )
    title: _JsonbTextStr | None = Field(
        default=None, description="New human-readable title; omit to leave unchanged."
    )
    version_label: _JsonbTextStr | None = Field(
        default=None,
        description="New caller-supplied version label; omit to leave unchanged.",
    )
    project: _JsonbTextStr | None = Field(
        default=None,
        description="New project scope for the document; omit to leave unchanged.",
    )
    tags: ListFieldPatch | None = Field(
        default=None,
        description=(
            "Patch operations on the tag set: {add?: list[str], remove?: list[str]}. "
            "At least one key required. Strict-conflict on add-present / "
            "remove-absent."
        ),
    )
    doc_type: str | None = Field(
        default=None,
        description="Must be a valid value in the vault's document_types configuration.",
    )
    authority_scope: _JsonbTextStr | None = Field(
        default=None,
        description="New authority scope; omit to leave unchanged.",
    )
    document_date: DocumentDateStr = Field(
        default=None,
        description="Document calendar date (YYYY-MM-DD).",
    )
    tier3_metadata: Tier3Patch | None = Field(
        default=None,
        description=(
            "Patch operations on tier3_metadata: {set?: dict, unset?: list[str]}. At "
            "least one key required. `set` overwrites existing keys (verb is literal);"
            " `unset` keys must currently be present (else 400 tier3_unset_conflict). "
            "The merged result is validated against the resolved doc_type's "
            "metadata_schema."
        ),
    )
    expected_version: str | None = Field(
        default=None,
        description=(
            "Optimistic-concurrency token (CAS-ADR-038 Primitive B): the "
            "document's `version_token` from a prior read, which pipeline work "
            "does not advance. Verified against the document's current version "
            "inside its per-document lock; a mismatch surfaces a `stale_read` "
            "per-item error without aborting the batch (CAS-ADR-029). When "
            "omitted, the write is last-writer-wins."
        ),
    )

    @model_validator(mode="before")
    @classmethod
    def _reject_legacy_metadata_patch_forms(cls, data: Any) -> Any:
        """Surface the structured ``legacy_form`` envelope on the bulk FastAPI transport.

        Mirror of the validator on ``UpdateMetadataRequest``; the bulk
        endpoint parses each item against ``BulkMetadataItem``, so the
        per-item bare-list / bare-dict shapes need the same pre-parse
        guard. See ``UpdateMetadataRequest._reject_legacy_metadata_patch_forms``.
        """
        if isinstance(data, dict):
            for field in ("tags", "tier3_metadata"):
                details = detect_legacy_form(field, data.get(field))
                if details is not None:
                    raise PydanticCustomError(
                        "legacy_form",
                        (
                            "{field} no longer accepts the {received_type} form. "
                            "Use the ops object: {example}"
                        ),
                        {
                            "field": details.field,
                            "received_type": details.received_type,
                            "example": details.example,
                        },
                    )
        return data


class BulkMetadataRequest(BaseModel):
    """Request body for the bulk metadata endpoint.

    Carries an ordered list of per-item metadata-patch requests. The list
    may be empty; the response then has an empty `results` array.
    """

    model_config = ConfigDict(extra="forbid")

    items: list[BulkMetadataItem] = Field(
        description=(
            "Items processed in order. A failed item does not roll back "
            "earlier-or-later successful items."
        ),
    )
    response_mode: ResponseMode | None = Field(
        default=None,
        description=(
            'Payload depth: "full" returns the complete `document`, with '
            '`semantic_abstract`; "light" omits `document`, retaining identity + status +'
            " warnings + error within the MCP budget. Failure entries retain full "
            "structured errors in either mode. Unset: more than 5 items defaults to "
            '"light", otherwise "full".'
        ),
    )
    agent: AgentNameStr | None = Field(
        default=None,
        description=AGENT_ARGUMENT_DESCRIPTION,
    )
    dry_run: bool = Field(
        default=False,
        description=(
            "Dry-run validates every item and computes would-be post-state; `changes` "
            "carries field-level deltas, including under `response_mode=light`. No writes"
            " or per-item override. Each item sees committed state at batch start, never "
            "earlier previews; dry-run sequentially dependent items separately for "
            "accuracy."
        ),
    )


class BulkMetadataItemResult(BaseModel):
    """Outcome record for a single item inside a bulk metadata response."""

    document_id: DocumentIdStr | None = Field(
        default=None,
        description=(
            "The target document id from the corresponding request item. "
            "Null only when the item supplied neither `document_id` nor "
            "`doc_id` (a `missing_document_identifier` error)."
        ),
    )
    status: Literal["success", "error"] = Field(
        description=(
            "`success` if the per-item patch committed; `error` if the "
            "item raised an error and the batch continued with the "
            "next item."
        )
    )
    document: Document | None = Field(
        default=None,
        description=(
            "The updated document record when `status=success`. Absent on "
            "error entries. Also absent on success entries when the "
            "request's `response_mode=light`."
        ),
    )
    warnings: list[str] | None = Field(
        default=None,
        description=(
            "Advisory messages, such as a deprecation warning when the item "
            "used a deprecated form, or a notice that the update was stored "
            "but the document's search index was not updated, naming the "
            "document and the repair."
        ),
    )
    error: dict | None = Field(
        default=None,
        description=(
            "Error envelope when `status=error`. Shape matches the MCP "
            "`error_response` envelope: `{error: <code>, message: <text>, "
            "detail: <dict>}` where `detail` is present iff the underlying "
            "error carries one."
        ),
    )
    changes: list[FieldChange] | None = Field(
        default=None,
        description=(
            "Field-level deltas the per-item patch would persist "
            "on a real run. Populated only when the envelope's "
            "`dry_run=true` and the per-item patch succeeds; null on "
            "real-run responses, error entries, and patches that touch "
            "no caller-supplied fields. Tier3 changes enumerate per-key "
            "with dotted paths (e.g., `tier3_metadata.severity`); tags "
            "carry the full ordered before/after lists. Preserved under "
            "`response_mode=light`."
        ),
    )


class BulkMetadataResponse(BaseModel):
    """Response body for the bulk metadata endpoint.

    Carries per-item outcomes plus aggregate counts. Aggregate counts are
    redundant with iterating `results` and exist for caller ergonomics.
    """

    results: list[BulkMetadataItemResult] = Field(description="Per-item outcomes in request order.")
    success_count: int = Field(ge=0, description="Number of items with `status=success`.")
    error_count: int = Field(ge=0, description="Number of items with `status=error`.")
    total: int = Field(ge=0, description="Total items processed; equals `len(results)`.")
    dry_run: bool = Field(
        default=False,
        description=(
            "True when the request set `dry_run=true`. Every "
            "per-item result reflects the dry-run path: success items "
            "carry the would-be projection of the post-patch document "
            "(subject to `response_mode`) and a `changes` block "
            "enumerating field-level deltas, and no state was written."
        ),
    )


class UpdateMetadataResponse(BaseModel):
    """Wrapper for single-item `update_metadata`.

    Promotes the bare-Document return so the dry-run flag has a home.
    The `document` field is the post-patch state — persisted on a real
    run, computed in memory on a dry-run (the "would-be projection").
    """

    document: Document = Field(
        description=(
            "The updated document record. On a real run, this is what "
            "was persisted (with `updated_at` advanced and "
            "`metadata_confirmed=true`). On a dry-run, this is the "
            "would-be projection of the post-patch state without those "
            "side effects."
        )
    )
    dry_run: bool = Field(
        default=False,
        description=(
            "True when the request set `dry_run=true`; in that "
            "case no state was written and `document` carries the "
            "would-be projection of the post-patch state."
        ),
    )
    changes: list[FieldChange] | None = Field(
        default=None,
        description=(
            "Field-level deltas the patch would persist on a "
            "real run. Populated only when `dry_run=true`; null on "
            "real-run responses and on dry-runs that touch no "
            "caller-supplied fields. Scalar field changes use the bare "
            "field name as `path`; tier3 changes enumerate per-key with "
            "dotted paths (e.g., `tier3_metadata.severity`); tags carry "
            "the full ordered before/after lists in `before`/`after`. "
            "Entries are sorted by `path` for determinism."
        ),
    )


class IngestResponse(BaseModel):
    """Returned by `POST /sage_vaults/{vault_id}/documents`.

    The endpoint is synchronous and returns after the three-stage
    ingestion pipeline completes.

    The REST endpoint is synchronous: `pipeline_status` is at a terminal
    value (`abstraction_complete`, `abstraction_skipped`, or `failed`)
    by the time this response is returned. The MCP `ingest_document` wrapper
    inverts this and returns early with a non-terminal status; that
    behavior is MCP-specific and does not affect the REST surface.
    """

    document: Document = Field(description="The ingested document record.")
    pipeline_status: PipelineStatus = Field(
        description="Terminal pipeline status reached during the synchronous ingest."
    )
    warnings: list[str] = Field(
        default_factory=list,
        description=(
            "Caller-facing warnings about the write. Names a created_by value that "
            "was ignored because the request authenticated as a different principal; "
            "a search-index write that failed after the change was stored, with the "
            "document it concerns and the repair; and a coverage record of the retained "
            "source that could not be confirmed, with the document it concerns."
        ),
    )


class DocTypeRequirements(BaseModel):
    """What a vault declares a document type requires of its typed metadata.

    Reported on an ingest preview and carried in the detail of a
    `tier3_schema_violation`, so a caller learns what would satisfy the
    refusal from the refusal itself rather than from a second call.

    The four field sets answer different questions and none substitutes
    for another. `required_tier3_fields` is frequently empty, because a
    schema more often refuses through `additionalProperties: false`, a
    pattern, or an enum than through a missing required key; the declared
    property names are what make such a refusal actionable.
    """

    doc_type: str = Field(description="The document type these requirements describe.")
    is_declared: bool = Field(
        description=(
            "Whether this doc_type appears in the vault's "
            "`document_types.doc_types` vocabulary at all. False means the "
            "value was resolved from caller metadata, a filename parse, the "
            "reused record's own doc_type on a force re-ingest, or predecessor "
            "inheritance without ever being declared."
        )
    )
    has_metadata_schema: bool = Field(
        description=(
            "Whether the doc_type declares a `metadata_schema`. A doc_type "
            "with none refuses any non-empty tier3_metadata outright, which "
            "is a different condition from a schema declaring no properties "
            "-- and the two are indistinguishable from the field lists alone."
        )
    )
    declared_tier3_fields: list[str] = Field(
        description=(
            "Sorted names of every property the doc_type's `metadata_schema` "
            "declares. Empty when no schema is declared, and also when a "
            "declared schema has no properties."
        )
    )
    required_tier3_fields: list[str] = Field(
        description=(
            "Sorted names the doc_type's `metadata_schema` lists as required. "
            "Empty when the schema declares no `required` list, which is the "
            "common case."
        )
    )
    unique_tier3_fields: list[str] = Field(
        description=(
            "Sorted names the doc_type declares under `unique_keys`, whose "
            "values must be unique within the doc_type: every chain head holds "
            "its value, archived ones included, and only a superseded "
            "predecessor is exempt. A collision raises "
            "`tier3_unique_constraint_violation`."
        )
    )
    active_unique_tier3_fields: list[str] | None = Field(
        default=None,
        description=(
            "Sorted subset of `unique_tier3_fields` whose uniqueness is "
            "enforced now. A declared field absent from it is not enforced, "
            "and a write setting it is refused with "
            "`tier3_unique_constraint_inactive`. Reported on an ingest "
            "preview; null where it was not evaluated, as in the detail of a "
            "`tier3_schema_violation`."
        ),
    )
    permitted_source_types: list[str] | None = Field(
        description=(
            "Source types the doc_type declares itself compatible with, or "
            "null when it declares none. Null means unconstrained, which is "
            "not the same as an empty list. These steer filename-based "
            "doc_type inference; they are not an ingest-time gate, so an "
            "ingest naming a source type outside this list is not refused "
            "for that reason."
        )
    )


class IngestPreview(BaseModel):
    """Returned in place of a document when `IngestRequest.dry_run` is true.

    A preview stops short of reading the source into the vault, so it can
    report neither the projected content hash nor anything the adapter
    would have extracted. What it can report is every verdict reachable
    from the delivered bytes and the vault's own configuration: the
    resolved document type, the duplicate verdict, the supersession
    verdict, and the requirement set the document type declares.
    """

    dry_run: Literal[True] = Field(
        description="Discriminator confirming nothing was persisted; always true."
    )
    would_create: bool = Field(
        description=(
            "Whether a real run with these arguments would create a new "
            "document. False when the delivered bytes are already held and "
            "`force` is not set, in which case a real run raises "
            "`duplicate_content`."
        )
    )
    resolved_doc_type: str = Field(
        description=(
            "The doc_type a real run would apply, resolved through the same "
            "precedence chain: caller metadata > filename parse (only when "
            "`needs_review` is true) > the reused record's own doc_type (only "
            "on a force re-ingest that reuses a record, the pinned one where "
            "`document_id` pins it) > predecessor inheritance > `misc`."
        )
    )
    resolved_source_type: SourceType = Field(
        description=(
            "The source type whose adapter a real run would project with, "
            "after extension-based inference fills an omitted value."
        )
    )
    source_content_hash: Sha256Str | None = Field(
        description=(
            "Canonical digest of the bytes the caller delivered. Null only "
            "for a source already resident in the vault store that carries "
            "no prior document record, whose digest a real run recovers "
            "from projection -- which a preview does not run."
        )
    )
    duplicate_of: DocumentIdStr | None = Field(
        description=(
            "Identifier of the document already holding these bytes, as "
            "delivered or as its retained copy, or null when none does. "
            "Where several hold them, the one named is a version a "
            "supersession has not retired, then one delivered as these bytes "
            "over one keeping them as its copy, lowest document id among "
            "equals, so the same call names the same document every time. "
            "Null is also reported, unevaluated, when "
            "`source_content_hash` is null."
        )
    )
    predecessor_id: DocumentIdStr | None = Field(
        description="The supersession target the caller named, echoed back, or null."
    )
    would_supersede: bool = Field(
        description=(
            "Whether a supersession was requested and passed prevalidation. False "
            "when no predecessor was named. An illegal current action raises "
            "`supersede_target_not_active`. A supersede rule from any document state "
            "into `relocated` raises `reserved_transition` even for another type. "
            "Forced previews recheck the predecessor's state as a real call does "
            "and refuse an existing edge with `supersedes_edge_exists` and a "
            "supersession that would close a loop with `supersession_cycle`."
        )
    )
    tier3_validated: bool = Field(
        description=(
            "Whether the reported verdict reflects a tier3_metadata "
            "validation. False when the caller supplied no payload: a real "
            "run would fall back to the adapter's extraction, which a "
            "preview cannot reach, so a real run may still refuse."
        )
    )
    requirements: DocTypeRequirements = Field(
        description=(
            "What `resolved_doc_type` declares its typed metadata must "
            "satisfy. Reported on every preview, not only a refusal, so a "
            "caller need not provoke an error to learn the shape."
        )
    )


class OpenDocumentResponse(BaseModel):
    """Returned after dispatching a read-only copy of a source file to the OS opener."""

    opened: Literal[True] = Field(
        description="Discriminator confirming the OS opener was dispatched; always true."
    )
    path: str = Field(
        description=(
            "Absolute filesystem path of the temporary read-only copy that was dispatched to "
            "the OS opener; never the retained source file."
        )
    )


class DocumentDownloadUrlResponse(BaseModel):
    """A short-lived, pre-authenticated URL for fetching a document's source bytes.

    Issued by the cloud vault-source document-store binding so a browser can fetch
    the source file directly from the backing store, without proxying the bytes
    through SAGE (CAS-ADR-043). Returned only under a binding that can mint such a
    URL; a binding that cannot refuses the request with a structured 501.
    """

    warnings: list[str] | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description=_RESPONSE_WARNINGS_DESCRIPTION,
    )
    processing_coverage: ProcessingCoverage = Field(
        default_factory=ProcessingCoverage,
        description=(
            "System-owned achieved processing coverage; "
            "unknown evidence does not imply completeness."
        ),
    )
    download_url: str = Field(
        description=(
            "Short-lived, pre-authenticated URL from which the document's source "
            "file can be fetched directly, bypassing SAGE. Valid for a limited time."
        )
    )


class LinkRequest(BaseModel):
    """Create an edge.

    `target_id` is required for all edge types except `retracts` (which
    uses `retracted_edge_id` instead). Anchor fields
    (`source_valid_from_version`, `target_valid_from_version`) are
    required, optional, or forbidden depending on the edge type's
    `resolution_policy` per CAS-ADR-017. Write-time validation enforces
    the policy-keyed invariant and returns 400 `edge_anchor_policy_violation`
    on violation. Creating an edge whose registry policy is `TBD` returns
    400 `tbd_policy_edge`.
    """

    source_id: DocumentIdStr = Field(description="Origin document ID.")
    target_id: DocumentIdStr | None = Field(
        default=None,
        description=(
            "Target document ID. Must be null on `retracts` edges; required "
            "for every other edge type."
        ),
    )
    edge_type: str = Field(description="Typed relationship between source and target.")
    source_valid_from_version: DocumentIdStr | None = Field(
        default=None,
        description=(
            "Document ID on the source chain where this edge becomes "
            "applicable. Required for policies `transitive_source` and "
            "`transitive_both`; also required (one-sided) for `retracts`. "
            "Must be null for policy `none` on non-retracts edges. Must lie "
            "in the supersedes lineage of source_id (or of the retracting "
            "chain head for `retracts`)."
        ),
    )
    target_valid_from_version: DocumentIdStr | None = Field(
        default=None,
        description=(
            "Document ID on the target chain where this edge becomes "
            "applicable. Required for policy `transitive_both`; must be null "
            "for policies `transitive_source`, `none`, and for `retracts` "
            "edges. Must lie in the supersedes lineage of target_id when "
            "supplied."
        ),
    )
    retracted_edge_id: EdgeIdStr | None = Field(
        default=None,
        description=(
            "Required for `retracts` edges; must identify an existing edge "
            "in this vault. Must be null for all other edge types."
        ),
    )
    notes: str | None = Field(default=None, description="Optional annotation.")
    rationale: str | None = Field(
        default=None,
        description="Decision rationale for creating this relationship.",
    )
    rationale_kind: RationaleKind | None = Field(
        default=None,
        description=(
            "Optional explicit discriminator (CAS-ADR-019). "
            "When omitted or null, the service derives the value from "
            "the rationale text prefix and falls back to `manual` for "
            "unrecognized or absent rationale. Callers should pass this "
            "only when they have stronger provenance information than "
            "the prefix-derivation rule."
        ),
    )
    synced_from_version: DocumentIdStr | None = Field(
        default=None,
        description=(
            "The source-chain version (document id) the content was "
            "copied or derived from at the moment this edge was "
            "asserted. Semantically meaningful on `sync_target` (Tier 1, "
            "populated automatically at re-ingestion when the Tier-1 "
            "inference subsystem ships) and `derived_from` (Tier 3, "
            "agent-supplied via create_edge). Distinct from "
            "`source_valid_from_version`, which records chain-scoped "
            "edge visibility per CAS-ADR-017 — the two must not be "
            "conflated. Unset = explicit null; never inferred from chain "
            "anchors."
        ),
    )
    synced_from_content_hash: Sha256Str | None = Field(
        default=None,
        description=(
            "The source document's `source_content_hash` captured at "
            "the moment this edge was asserted. Optional companion to "
            "`synced_from_version`; recommended on derivations because "
            "version labels are reused and can drift from content "
            "(in-place edits). Accepted as `sha256:<hex>` or bare "
            "hex, digest in either case; normalized to `sha256:` + 64 "
            "lowercase hex on the way in, and always returned in that "
            "form; "
            "unset = explicit null."
        ),
    )
    dry_run: bool = Field(
        default=False,
        description=(
            "When true, run all validators (including "
            "the natural-key pre-check) and compute the would-be "
            "projection of the edge, but do NOT persist. The response "
            "carries the would-be `edge` with the nil-UUID sentinel id "
            "`00000000-0000-0000-0000-000000000000` (or the existing "
            "edge id on a natural-key collision, with `created=false`) "
            "and `dry_run=true`. Note: link is an edge mutation, not a "
            "document field mutation, so the change surface is the "
            "existing `edge` field rather than a separate `changes` "
            "block. The process-wide link lock is still "
            "acquired so the preview is consistent with concurrent link "
            "writes."
        ),
    )


class LinkResponse(BaseModel):
    """wrapper for `create_edge` return.

    Promotes the previously-hand-constructed `{edge, created, ...}`
    dict to a real schema so the dry-run flag has a home.
    """

    edge: Edge = Field(
        description=(
            "The edge record. On a real run, this is the persisted edge "
            "(with `created=true`) or the existing edge that was matched "
            "by the natural-key idempotency check (with `created=false`). "
            "On a dry-run, this is the would-be edge with the nil-UUID "
            "sentinel id `00000000-0000-0000-0000-000000000000` (or the "
            "existing edge id on a natural-key hit)."
        )
    )
    created: bool = Field(
        description=(
            "True iff a new edge would be (or was) created. False on "
            "the natural-key idempotency path where an edge already "
            "exists for `(source, target, edge_type)`."
        )
    )
    existing_rationale: str | None = Field(
        default=None,
        description=(
            "When `created=false`, the rationale stored on the existing "
            "edge that satisfied the idempotency check. Null otherwise."
        ),
    )
    dry_run: bool = Field(
        default=False,
        description=(
            "True when the request set `dry_run=true`; in that "
            "case no state was written and `edge` carries the would-be "
            "projection of the edge that would be persisted (nil-UUID "
            "sentinel id, or the existing edge id on a natural-key hit). "
            "Note: link is an edge mutation, not a document field "
            "mutation, so the change surface is the existing `edge` "
            "field rather than a separate `changes` block."
        ),
    )


class BulkLinkItem(BaseModel):
    """One edge-creation request inside a bulk batch.

    Mirrors ``LinkRequest`` field-for-field except for the envelope-level
    ``dry_run`` (which lives on ``BulkLinkRequest`` and is propagated to
    each item; per-item override is not supported per CAS-ADR-029).
    """

    model_config = {"extra": "forbid"}

    source_id: DocumentIdStr = Field(description="Origin document ID.")
    target_id: DocumentIdStr | None = Field(
        default=None,
        description=(
            "Target document ID. Must be null on `retracts` edges; required "
            "for every other edge type."
        ),
    )
    edge_type: str = Field(description="Typed relationship between source and target.")
    source_valid_from_version: DocumentIdStr | None = Field(
        default=None,
        description=(
            "Document ID on the source chain where this edge becomes applicable. "
            "Required for policies `transitive_source` and `transitive_both`; also "
            "required (one-sided) for `retracts`. Must be null for policy `none` on "
            "non-retracts edges. Must lie in the supersedes lineage of source_id (or "
            "of the retracting chain head for `retracts`)."
        ),
    )
    target_valid_from_version: DocumentIdStr | None = Field(
        default=None,
        description=(
            "Document ID on the target chain where this edge becomes applicable. "
            "Required for policy `transitive_both`; must be null for policies "
            "`transitive_source`, `none`, and for `retracts` edges. Must lie in the "
            "supersedes lineage of target_id when supplied."
        ),
    )
    retracted_edge_id: EdgeIdStr | None = Field(
        default=None,
        description="Required for `retracts` edges; null for every other edge type.",
    )
    notes: _JsonbTextStr | None = Field(default=None, description="Optional annotation.")
    rationale: _JsonbTextStr | None = Field(
        default=None,
        description="Decision rationale for creating this relationship.",
    )
    rationale_kind: RationaleKind | None = Field(
        default=None,
        description=(
            "Optional explicit discriminator (CAS-ADR-019). When omitted or null, the "
            "service derives the value from the rationale text prefix and falls back "
            "to `manual` for unrecognized or absent rationale. Callers should pass "
            "this only when they have stronger provenance information than the "
            "prefix-derivation rule."
        ),
    )
    synced_from_version: DocumentIdStr | None = Field(
        default=None,
        description=(
            "The source-chain version (document id) the content was copied or derived "
            "from at the moment this edge was asserted. Meaningful on `sync_target` "
            "and `derived_from` edges. Distinct from `source_valid_from_version`, "
            "which records chain-scoped edge visibility; the two must not be "
            "conflated. Unset = explicit null; never inferred from chain anchors."
        ),
    )
    synced_from_content_hash: Sha256Str | None = Field(
        default=None,
        description=(
            "The source document's `source_content_hash` captured at the moment this "
            "edge was asserted. Optional companion to `synced_from_version`; "
            "recommended on derivations because version labels are reused and can "
            "drift from content. Accepted as `sha256:<hex>` or bare hex, digest in "
            "either case; normalized to `sha256:` + 64 lowercase hex on the way in; "
            "unset = explicit null."
        ),
    )


#: The item model each batch operation validates its ``items`` against, keyed
#: by the operation name both surfaces share (the MCP tool and the REST
#: operationId). The one binding: the tools read their item model from it, and
#: a refused key is redirected to a sibling operation through it.
BATCH_ITEM_MODELS: dict[str, type[BaseModel]] = {
    "update_lifecycles": BulkLifecycleItem,
    "update_metadata": BulkMetadataItem,
    "create_edges": BulkLinkItem,
}


class BulkLinkRequest(BaseModel):
    """Request body for the bulk-link endpoint.

    Carries an ordered list of per-item edge-creation requests. The list
    may be empty; the response then has an empty ``results`` array.
    """

    model_config = ConfigDict(extra="forbid")

    items: list[BulkLinkItem] = Field(
        description=(
            "Items processed in order. A failed item does not roll back "
            "earlier-or-later successful items."
        ),
    )
    response_mode: ResponseMode | None = Field(
        default=None,
        description=(
            'Per-item payload depth. "full" returns '
            "each success item's complete `edge` body (the persisted "
            'edge, or the would-be edge under dry-run); "light" strips '
            "the per-item `edge` field entirely, returning only "
            "identity + status + created + existing_rationale + error so "
            "the response stays inside the MCP inline-output budget. "
            "Failure entries carry the full structured error envelope "
            "regardless of mode. When unset, batches with more than 5 "
            'items default to "light", smaller batches default to "full".'
        ),
    )
    agent: AgentNameStr | None = Field(
        default=None,
        description=AGENT_ARGUMENT_DESCRIPTION,
    )
    dry_run: bool = Field(
        default=False,
        description=(
            "When true, every item runs in dry-run "
            "mode — validators execute (including the natural-key "
            "pre-check), the would-be projection of the edge is computed, "
            "and each per-item result carries the would-be `edge` with "
            "the nil-UUID sentinel id (or the existing edge id on a "
            "natural-key hit, with `created=false`). No persistence "
            "occurs. Note: link is an edge mutation, not a document "
            "field mutation, so the change surface is the per-item "
            "`edge` field (subject to `response_mode`) rather than a "
            "separate `changes` block. Envelope-level only; "
            "per-item override is not supported. **Limitation:** each "
            "item's dry-run is evaluated against the committed state at "
            "batch start; no item's would-be effects are visible to "
            "subsequent items. For full preview accuracy under "
            "sequential dependencies (e.g., item N creates an edge and "
            "item N+1 references it via retracted_edge_id), dry-run "
            "each item separately."
        ),
    )


class BulkLinkItemResult(BaseModel):
    """Outcome record for a single item inside a bulk-link response."""

    source_id: DocumentIdStr = Field(
        description="Echoed from the request item for caller correlation."
    )
    target_id: DocumentIdStr | None = Field(
        default=None,
        description=(
            "Echoed from the request item for caller correlation. Null on "
            "`retracts` items (where the request also carries null)."
        ),
    )
    edge_type: str = Field(description="Echoed from the request item for caller correlation.")
    status: Literal["success", "error"] = Field(
        description=(
            "`success` if the per-item link committed (real-run) or would "
            "have committed (dry-run); `error` if the item raised an "
            "error and the batch continued with the next item."
        )
    )
    edge: Edge | None = Field(
        default=None,
        description=(
            "The edge record when `status=success`. Absent on error "
            "entries. Also absent on success entries when the request's "
            "`response_mode=light`. On a real run this is the "
            "persisted edge (with `created=true`) or the existing edge "
            "that satisfied the natural-key idempotency check (with "
            "`created=false`). On a dry-run this is the would-be edge "
            "with the nil-UUID sentinel id (or the existing edge id on a "
            "natural-key hit)."
        ),
    )
    created: bool | None = Field(
        default=None,
        description=(
            "Idempotency flag. True iff a new edge was (or would "
            "be) created for this item; false on the natural-key "
            "idempotency path where an edge already exists for "
            "`(source, target, edge_type)`. Null on error entries."
        ),
    )
    existing_rationale: str | None = Field(
        default=None,
        description=(
            "When `created=false`, the rationale stored on the existing "
            "edge that satisfied the idempotency check. Null on "
            "create-path successes and on error entries. Preserved under "
            "`response_mode=light` so callers can distinguish the no-op "
            "outcome from a fresh insert without the full `edge` body."
        ),
    )
    error: dict | None = Field(
        default=None,
        description=(
            "Error envelope when `status=error`. Shape matches the MCP "
            "`error_response` envelope: `{error: <code>, message: <text>, "
            "detail: <dict>}` where `detail` is present iff the "
            "underlying error carries one."
        ),
    )


class BulkLinkResponse(BaseModel):
    """Response body for the bulk-link endpoint.

    Carries per-item outcomes plus aggregate counts. Aggregate counts are
    redundant with iterating ``results`` and exist for caller ergonomics.
    """

    results: list[BulkLinkItemResult] = Field(description="Per-item outcomes in request order.")
    success_count: int = Field(
        ge=0,
        description="Number of items with `status=success`.",
    )
    error_count: int = Field(
        ge=0,
        description="Number of items with `status=error`.",
    )
    total: int = Field(
        ge=0,
        description="Total items processed; equals `len(results)`.",
    )
    dry_run: bool = Field(
        default=False,
        description=(
            "True when the request set `dry_run=true`. Every "
            "per-item result reflects the dry-run path: success items "
            "carry the would-be edge (subject to `response_mode`) with "
            "the nil-UUID sentinel id on the create path or the existing "
            "edge id on a natural-key hit, and no state was written."
        ),
    )


class UnlinkResponse(BaseModel):
    """Returned after deleting (or previewing the deletion of) a production edge."""

    deleted: bool = Field(
        description=("True on a successful real-run deletion. False on a dry-run preview.")
    )
    edge_id: EdgeIdStr = Field(description="Id of the edge that was (or would be) deleted.")
    dry_run: bool = Field(
        default=False,
        description=(
            "True when the unlink call set `dry_run=true`; in "
            "that case no state was written and `preview_edge` carries "
            "the would-be projection of the edge that would be deleted. "
            "Note: unlink is an edge mutation, not a document field "
            "mutation, so the change surface is the existing "
            "`preview_edge` field rather than a separate `changes` "
            "block."
        ),
    )
    preview_edge: Edge | None = Field(
        default=None,
        description=("On a dry-run, the existing edge that would be deleted. Null on a real-run."),
    )


class ResolutionPathEntry(BaseModel):
    """One decision event from the chain-scoped edge resolver (CAS-ADR-017).

    Discriminated by `event_type`.
    """

    event_type: Literal["anchor_hit", "anchor_miss", "retracts_applied", "tombstone_applied"] = (
        Field(
            description=(
                "anchor_hit: the edge's anchor was found in the queried "
                "version's supersedes lineage. The edge may still be suppressed. "
                "anchor_miss: anchor lay outside the lineage; edge "
                "suppressed. retracts_applied: a `retracts` edge in the "
                "queried lineage caused this edge to be suppressed. "
                "tombstone_applied: a `merged_from` tombstone "
                "(valid_until_version set) caused this edge to be "
                "suppressed at the queried version."
            )
        )
    )
    edge_id: EdgeIdStr = Field(description="The edge id whose resolution produced this event.")
    anchor_field: Literal["source_valid_from_version", "target_valid_from_version"] | None = Field(
        default=None,
        description="Which anchor was checked. Populated for anchor_hit and anchor_miss.",
    )
    anchor_version: str | None = Field(
        default=None,
        description=(
            "The document ID stored in the anchor field at the time of the "
            "check. Populated for anchor_hit and anchor_miss."
        ),
    )
    retracted_edge_id: EdgeIdStr | None = Field(
        default=None,
        description=(
            "On retracts_applied: the edge id of the `retracts` edge whose "
            "application produced this event."
        ),
    )
    tombstone_version: str | None = Field(
        default=None,
        description="On tombstone_applied: the valid_until_version that tombstoned the edge.",
    )


class TraverseRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    start_id: DocumentIdStr = Field(description="Document ID to start traversal from.")
    edge_type: str | None = Field(
        default=None,
        description=("Edge type to follow. If omitted, all edge types are traversed."),
    )
    direction: TraversalDirection = Field(
        default=TraversalDirection.OUTBOUND,
        description=(
            "Traversal direction relative to the starting document. "
            "Choosing `both` never lists the start as a node or counts an edge twice."
        ),
    )
    depth: int = Field(
        default=3,
        ge=1,
        le=50,
        description="Maximum traversal depth.",
    )
    debug: bool = Field(
        default=False,
        description=(
            "When true, the response populates `resolution_path` with a "
            "per-event trace of chain-scoped resolution decisions (anchor "
            "hits and misses, retractions applied, tombstones applied). "
            "Opt-in; response is unchanged when false."
        ),
    )


class TraversalNode(BaseModel):
    """A node encountered during graph traversal.

    Depth is the shortest visible distance. The newest visible edge can
    come from a longer path. The smaller edge id breaks timestamp ties.
    Counts include every visible edge reaching this document, by type.
    """

    document: DocumentSummary = Field(
        description="Compact summary of the document encountered at this node."
    )
    edge: Edge = Field(
        description="The newest visible edge leading to this document by created_at, "
        "ties broken by the smaller edge id."
    )
    depth: int = Field(description="Traversal depth (1 = direct neighbor of start node).")
    edge_counts: dict[str, int] = Field(
        default_factory=lambda: {},
        description=(
            "Edge count by type. Keys are edge type strings, values are the "
            "number of edges of that type connecting to this document from "
            "the traversal path. When the traversal is filtered by "
            "edge_type, only the filtered type(s) appear as keys."
        ),
    )

    @classmethod
    def from_traversal(
        cls,
        document: "DocumentSummary",
        edge: "Edge",
        depth: int,
        edge_counts: dict[str, int],
    ) -> "TraversalNode":
        """Build a TraversalNode from its component parts.

        Single owner of the (DocumentSummary, Edge, depth, edge_counts) →
        TraversalNode projection per the *CAS Projection-Point Audit
        Conventions* steering document (cas vault,
        doc_type=steering_document). The exhaustive-fields test
        `test_from_traversal_populates_every_traversal_node_field` in
        `tests/sage/test_graph_ops.py` fails closed if a field is added
        to TraversalNode but not wired through this factory.
        """
        return cls(
            document=document,
            edge=edge,
            depth=depth,
            edge_counts=edge_counts,
        )


class TraverseResponse(BaseModel):
    start_id: DocumentIdStr = Field(description="The document ID traversal started from.")
    nodes: list[TraversalNode] = Field(
        description="Traversal nodes ordered by depth, then by edge insertion order."
    )
    resolution_path: list[ResolutionPathEntry] | None = Field(
        default=None,
        description=(
            "Per-event trace of chain-scoped resolution decisions. Present "
            "only when the request set `debug: true`; otherwise null / "
            "omitted. Useful for diagnosing why an expected edge was "
            "suppressed or why an unexpected edge surfaced."
        ),
    )
    truncated: bool = Field(
        default=False,
        description=(
            "True when the walk reached the server's row limit and stopped "
            "early. `nodes` and their `edge_counts` are then incomplete; "
            "narrow the walk with `edge_type`, `direction`, or a smaller "
            "`depth`."
        ),
    )
    warnings: list[str] | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description=_RESPONSE_WARNINGS_DESCRIPTION,
    )
    read_meta: ReadMeta = Field(
        default_factory=ReadMeta.bodiless,
        description=_STAMPED_READ_META_DESCRIPTION,
    )


class ChainRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    document_id: DocumentIdStr = Field(
        description=(
            "Document ID to start the chain walk from. The walk proceeds in "
            "both directions from this document."
        )
    )
    edge_type: str = Field(
        default="supersedes",
        description=(
            "Edge type to follow. Defaults to `supersedes`, the version "
            "history of the document. The chain walk follows only this edge "
            "type in both directions."
        ),
    )
    limit: int | None = Field(
        default=None,
        ge=1,
        description=(
            "Maximum number of chain entries to return after offset is "
            "applied. Null (default) returns the entire chain. Pagination "
            "is caller-side slicing performed on the full chain returned "
            "by the graph walk; the walk itself is unbounded."
        ),
    )
    offset: int = Field(
        default=0,
        ge=0,
        description=(
            "Number of chain entries to skip from the start of the "
            "ordered chain before applying `limit`. Used together with "
            "`limit` to page through long chains."
        ),
    )


class ChainEntry(BaseModel):
    id: DocumentIdStr = Field(description="Document ID.")
    title: str = Field(description="Human-readable title of this chain entry's document.")
    version_label: str | None = Field(
        default=None,
        description="Caller-supplied version label for this entry, when set; null otherwise.",
    )
    lifecycle_status: str = Field(
        description="Lifecycle state of this entry's document at the time the chain was walked."
    )
    document_date: DocumentDateStr = Field(
        default=None,
        description="Authoritative content date (YYYY-MM-DD) if available.",
    )
    position: int = Field(
        description="Zero-based ordinal position in the chain (0 = tail, length-1 = head)."
    )

    @classmethod
    def from_chain_row(cls, row: dict, position: int) -> "ChainEntry":
        """Build a ChainEntry from a chain-walk CTE row dict and position.

        Single owner of the chain-walk row dict -> ChainEntry projection per the
        *CAS Projection-Point Audit Conventions* steering document (cas vault,
        doc_type=steering_document). The exhaustive-fields test
        ``test_from_chain_row_populates_every_chain_entry_field`` in
        ``tests/sage/test_graph_ops.py`` fails closed if a field is added to
        ChainEntry but not wired through this factory.

        The row dict is the per-document shape produced by
        ``GraphStore.chain_walk`` (keys: ``doc_id``, ``title``, ``version_label``,
        ``lifecycle_status``, ``document_date``). ``position`` is supplied by
        the caller's chain-ordering pass.
        """
        return cls(
            id=row["doc_id"],
            title=row["title"],
            version_label=row["version_label"],
            lifecycle_status=row["lifecycle_status"],
            document_date=row["document_date"],
            position=position,
        )


class ChainResponse(BaseModel):
    chain: list[ChainEntry] = Field(
        description=(
            "Ordered list of documents in the chain, from tail (position 0) "
            "to head. Each entry's position is its index in the full chain, "
            "so a page taken with limit or offset keeps those absolute "
            "positions rather than renumbering from zero."
        )
    )
    head_id: DocumentIdStr = Field(
        description="Document ID of the chain head (latest version / terminal node)."
    )
    tail_id: DocumentIdStr = Field(
        description="Document ID of the chain tail (original / root node)."
    )
    query_position: int = Field(
        description="Zero-based position of the queried document within the chain."
    )
    length: int = Field(
        description=(
            "Number of entries carried in this response, after limit and "
            "offset are applied. Read total_length for the size of the "
            "whole chain."
        )
    )
    total_length: int = Field(description="Total number of documents in the full chain.")
    is_linear: bool = Field(
        description=(
            "True if the chain is strictly linear (no forks or merges). "
            "False indicates a data quality issue where multiple documents "
            "share a predecessor or successor of the specified edge type."
        )
    )
    available_edge_types: list[str] | None = Field(
        default=None,
        description=(
            "Other edge types observed on the queried document, surfaced as "
            "a hint when the requested edge_type produced no chain."
        ),
    )
    read_meta: ReadMeta = Field(
        default_factory=ReadMeta.bodiless,
        description=_STAMPED_READ_META_DESCRIPTION,
    )


class PreconditionCheck(BaseModel):
    target_id: DocumentIdStr = Field(
        description=(
            "Document ID of the dependency target as the depends_on edge stores it, "
            "which may be a superseded version."
        )
    )
    head_id: DocumentIdStr | None = Field(
        default=None,
        description=(
            "Head of the target's supersedes chain: the version the dependency is "
            "judged on. Equals target_id when the target has not been superseded; "
            "null when the vault does not hold the target or its chain has no single head."
        ),
    )
    title: str | None = Field(
        default=None,
        description=(
            "Title of the chain head the dependency is judged on; null when the vault "
            "does not hold the target or its chain has no single head."
        ),
    )
    doc_type: str | None = Field(
        default=None,
        description=(
            "doc_type of the chain head the dependency is judged on; null when the "
            "vault does not hold the target, its chain has no single head, or the head has none."
        ),
    )
    required: str = Field(
        description=(
            "Required condition, derived from the vault's lifecycle "
            "configuration: the states whose satisfies_dependency setting "
            'resolves true (e.g., "active or completed" under the base '
            "lifecycle)."
        )
    )
    actual: str = Field(
        description=(
            'Actual state found: the chain head\'s lifecycle status (e.g., "active"), '
            '"not found" when the vault does not hold the target, '
            '"forked (N heads)" when more than one head is reachable forward from the '
            'stored target, "cyclic (no head)" when every version reachable forward is '
            'itself superseded (a cycle with no exit), or "failed (pipeline_incomplete)" '
            "when the head's pipeline failed, which is reported ahead of the lifecycle "
            "status rather than alongside it."
        )
    )
    satisfied: bool = Field(
        description="True when the actual state meets the required condition for this target."
    )


class PreconditionResult(BaseModel):
    document_id: DocumentIdStr = Field(
        description="Identifier of the document whose preconditions were checked."
    )
    satisfied: bool = Field(description="True if all dependencies are satisfied.")
    checks: list[PreconditionCheck] = Field(
        description="Per-target check results making up this precondition evaluation."
    )
    read_meta: ReadMeta = Field(
        default_factory=ReadMeta.bodiless,
        description=_STAMPED_READ_META_DESCRIPTION,
    )


# ---------------------------------------------------------------------------
# Discover (retrieval) models
# ---------------------------------------------------------------------------


class ProvenanceFilter(BaseModel):
    """Write-provenance filter: every key given must match exactly (CAS-ADR-056).

    A key set to null matches a document whose field is null; a key left out
    constrains nothing.
    """

    model_config = ConfigDict(extra="forbid")

    created_by: str | None = Field(
        default=None,
        description=(
            "Stable key of the principal that created the document, or a display "
            "name, matched case-insensitively to keys by their latest name."
        ),
    )
    created_client: str | None = Field(
        default=None, description="Client the creating request came through."
    )
    created_agent: str | None = Field(
        default=None, description="Name of the agent asserted at creation."
    )
    last_modified_by: str | None = Field(
        default=None,
        description=(
            "Stable key of the principal that made the most recent modification, "
            "or a display name, matched case-insensitively to keys by their latest "
            "name."
        ),
    )
    last_modified_client: str | None = Field(
        default=None, description="Client the most recent modification came through."
    )
    last_modified_agent: str | None = Field(
        default=None, description="Name of the agent asserted at the most recent modification."
    )

    # Principal field -> the keys its value resolved to. Set by the retrieval
    # service before the filter reaches storage; never on the wire.
    _resolved: dict[str, tuple[str, ...]] = PrivateAttr(default_factory=dict)

    def constraints(self) -> dict[str, str | None]:
        """The keys the caller set, with their values, null included."""
        return {key: getattr(self, key) for key in self.model_fields_set}

    def resolved(self, keys: dict[str, tuple[str, ...]]) -> ProvenanceFilter:
        """A copy whose principal fields execute on ``keys`` rather than the value given."""
        copy = self.model_copy()
        copy._resolved = dict(keys)
        return copy

    def store_constraints(self) -> dict[str, str | tuple[str, ...] | None]:
        """The constraints storage executes: a resolved principal field as its key set."""
        return {key: self._resolved.get(key, value) for key, value in self.constraints().items()}


class RetrievalFilters(BaseModel):
    """Metadata filters applied before retrieval.

    Used when scope is "filtered", but also applicable as additional
    constraints with other scopes.
    """

    # extra="forbid": unknown filter keys raise rather than silently
    # drop. The previous default ("ignore") turned a typo like
    # ``{"tickett_id": "..."}`` into a no-op match-everything filter; the
    # translator in sage.api.errors now converts the extra_forbidden
    # ValidationError into a typed UnknownFilterKeyError envelope.
    model_config = ConfigDict(extra="forbid")

    doc_type: str | None = Field(
        default=None, description="Filter by vault-configured document type."
    )
    project: str | None = Field(default=None, description="Filter by project identifier.")
    lifecycle_status: str | None = Field(default=None, description="Filter by lifecycle state.")
    # Nullable like every sibling, and for the same reason: the
    # target-axis validator reads "did the caller supply this" off the
    # field being None, so a boolean defaulting to False is supplied on
    # every request and rejects the edges target outright. None and
    # False both mean "do not narrow".
    exclude_terminal_lifecycle: bool | None = Field(
        default=None,
        description=(
            "Exclude documents whose lifecycle state the vault declares "
            "terminal. The excluded set is resolved from the vault's own "
            "lifecycle configuration, so a caller narrows to the open "
            "population without enumerating states the vault owns. Conjoins "
            "with `lifecycle_status` rather than replacing it, and is a "
            "no-op in a vault that declares no terminal state. Matches the "
            "population the doc-scoped health indicators count."
        ),
    )
    tags: list[str] | None = Field(
        default=None,
        description="Filter by tags (documents must have all specified tags).",
    )
    # Typed on the element, matching the same field name on
    # Tier3UniquenessCollision. Storage resolves this filter by SQL equality
    # against minted ids, so a malformed entry matched nothing and returned a
    # successful empty result the caller could not tell apart from a
    # well-formed id with no matches. Rejection is whole-request: one unusable
    # entry fails the call rather than being silently dropped from the set.
    document_ids: list[DocumentIdStr] | None = Field(
        default=None,
        description=(
            'Restrict to a specific set of documents. Used with scope "specific". '
            "A malformed id rejects the request with invalid_document_id (400) "
            "rather than resolving to no match."
        ),
    )
    pipeline_status: str | None = Field(
        default=None,
        description=(
            'Filter by pipeline status (e.g., "failed", '
            '"abstraction_complete"). Overrides the default exclusion '
            "of failed-pipeline documents."
        ),
    )
    source_type: SourceType | None = Field(
        default=None,
        description=(
            "Filter by the source artifact format the document was "
            'ingested from (e.g. "docx", "markdown"). Typed against the '
            "SAGE SourceType enum, so a value outside the closed set is "
            "rejected at validation time via invalid_filter_value rather "
            "than silently returning zero rows."
        ),
    )
    tier3_metadata: dict | None = Field(
        default=None,
        description=(
            "Tier 3 (per-doc_type typed metadata) filter, applied in SQL. "
            "Each key/value pair in the dict is matched against the "
            "document's `tier3_metadata` dict via exact equality, compared "
            "by JSON type: a string matches a stored string, and a number, "
            "integer, or boolean matches a stored value of that same JSON "
            "type. Numbers compare by value rather than by rendered text, "
            "so a stored 1.0 matches a filter of 1. A value of null matches "
            "documents whose stored field is either null or absent from the "
            "tier3_metadata dict. All pairs AND together; an empty dict is "
            "treated as no filter. For a field declared as a list of "
            'scalars, the value may instead be an operator object: {"contains": v} '
            '(the list holds v), {"any": [...]} (at least one), '
            '{"all": [...]} (every one, in any order) or {"none": '
            "[...]} (none of them; a document lacking the field matches). "
            "Several operators on one field AND together. An operator "
            "applies only to documents whose doc_type declares the field "
            "as a list of scalars. An operand outside the declared enum is refused "
            "with invalid_filter_value listing the valid values; an "
            "operator on a field no doc_type in scope declares as a list of "
            "scalars, "
            "or a malformed operand, with invalid_filter_shape. A bare "
            "list keeps exact equality. Where the field is declared format: "
            "date-time, a date-time literal matches every spelling of the "
            "same instant. A field declared format: date or date-time also "
            'accepts a range object: {"gt"|"gte"|"lt"|"lte": bound}, one '
            "or more, all of which must hold, applied only to documents whose "
            "doc_type declares the field so. A bound takes the field's own "
            "format; a malformed bound, a range on any other field, or one on "
            "a field the doc_types in scope declare in different formats is "
            "refused with invalid_filter_shape. A stored value that does not "
            "satisfy the format matches no range."
        ),
    )
    provenance: ProvenanceFilter | None = Field(
        default=None,
        description=(
            "Write-provenance filter: every key given must match exactly. Keys: "
            "created_by, created_client, created_agent, last_modified_by, "
            "last_modified_client, last_modified_agent. An agent key matches the "
            "agent's name; null matches a field that is null. created_by and "
            "last_modified_by also accept a display name, resolved to keys and "
            "reported in hints."
        ),
    )
    # Edge-only filter keys. Valid only when the DiscoverRequest
    # targets edges; document-targeting requests that set these are rejected
    # at the DiscoverRequest model_validator (mode_parameter_mismatch).
    source_id: DocumentIdStr | None = Field(
        default=None,
        description=(
            "Edge-only filter. Filter edges by source document "
            'id. Valid only when target="edges"; document-target '
            "requests that set this are rejected via "
            "mode_parameter_mismatch."
        ),
    )
    target_id: DocumentIdStr | None = Field(
        default=None,
        description=(
            "Edge-only filter. Filter edges by target document "
            'id. Valid only when target="edges". Note: retracts-type '
            "edges have target_id=NULL and are not selected by this "
            "filter."
        ),
    )
    edge_type: str | None = Field(
        default=None,
        description=(
            "Edge-only filter. Filter edges by edge_type (e.g., "
            '"references", "depends_on"). Valid only when target="edges". '
            "Use list_edge_types to discover the vault's names. "
            "An undefined name returns undeclared_edge_type."
        ),
    )


# Document-only filter keys that must NOT be set when target="edges".
_DOC_ONLY_FILTER_KEYS: tuple[str, ...] = (
    "provenance",
    "doc_type",
    "project",
    "lifecycle_status",
    "exclude_terminal_lifecycle",
    "tags",
    "document_ids",
    "pipeline_status",
    "source_type",
    "tier3_metadata",
)

# Edge-only filter keys that must NOT be set when target="documents".
_EDGE_ONLY_FILTER_KEYS: tuple[str, ...] = (
    "source_id",
    "target_id",
    "edge_type",
)

# Where a request parameter rejected by the edges and facets targets is
# still accepted. The two sets differ: retrieval and ranking parameters
# have meaning only for the document target, while the pagination and
# payload-shape knobs are refused by facets alone -- a facets response
# carries at most one row per facet field -- and remain open to edges.
_DOCUMENTS_ONLY: list[str] = [RetrievalTarget.DOCUMENTS.value]
_DOCUMENTS_AND_EDGES: list[str] = [
    RetrievalTarget.DOCUMENTS.value,
    RetrievalTarget.EDGES.value,
]

# Request parameters the edges and facets targets refuse, each with the
# default that marks "not supplied" and the targets that still accept it.
# Only explicitly non-default values are flagged, so a caller can leave
# the other knobs alone.
#
# `query` and `heading_path` are deliberately absent from both. Each is
# already refused on the mode axis above, and both targets require
# catalog mode -- which neither parameter permits -- so no combination
# reaches a target-axis rejection for them. Listing them here would add a
# rule that cannot fire and would drift from the reachable one.
_EDGE_FORBIDDEN_PARAMS: tuple[tuple[str, object, list[str]], ...] = (
    ("document_id", None, _DOCUMENTS_ONLY),
    ("min_relevance", None, _DOCUMENTS_ONLY),
    ("sort_by", None, _DOCUMENTS_ONLY),
    ("sort_order", None, _DOCUMENTS_ONLY),
    ("include_abstracts", False, _DOCUMENTS_ONLY),
)

# The facets target refuses everything the edges target does, and the
# pagination and payload-shape knobs besides: a facets response carries
# at most one row per facet field, bounded by the field set rather than
# by the corpus, so limit, offset, sort and response_mode have nothing to
# act on. Those three remain valid on edges, which is why their accepted
# set is wider.
_FACET_FORBIDDEN_PARAMS: tuple[tuple[str, object, list[str]], ...] = (
    *_EDGE_FORBIDDEN_PARAMS,
    ("response_mode", None, _DOCUMENTS_AND_EDGES),
    ("limit", 10, _DOCUMENTS_AND_EDGES),
    ("offset", 0, _DOCUMENTS_AND_EDGES),
)

# Targets defined under exactly one mode. Catalog is the only mode either of
# them accepts, so on these paths the mode argument selects nothing and a
# caller who named the target has already determined it.
_CATALOG_ONLY_TARGETS: frozenset[str] = frozenset(
    {RetrievalTarget.EDGES.value, RetrievalTarget.FACETS.value}
)


class DiscoverRequest(BaseModel):
    """Retrieval request. Required fields vary by mode.

    - semantic: query is required.
    - keyword: query is required. Use query="*" for filter-only listing.
    - catalog: query is refused, not merely unnecessary. Returns
      document-level metadata only (no chunks or scores). Queries the graph
      store directly with filter predicates. Supports pagination via
      limit + offset.
    - deterministic: document_id and heading_path are required.
    """

    model_config = ConfigDict(extra="forbid")

    mode: RetrievalMode = Field(
        default=RetrievalMode.SEMANTIC,
        description=(
            "Retrieval mode selecting the underlying query strategy. "
            "Defaults to semantic, except that a request naming a "
            "catalog-only target (edges, facets) and no mode resolves to "
            "catalog, the one mode those targets accept. A mode supplied "
            "explicitly is never changed: a non-catalog one is still "
            "rejected via mode_parameter_mismatch rather than corrected."
        ),
    )
    query: str | None = Field(
        default=None,
        description=(
            "Search text for semantic or keyword mode; catalog/deterministic refuse query. "
            "Only documents target accepts it. Semantic input is capped at 32,768 Unicode "
            "code points: shorten or split larger queries. Keyword input has no embedding cap."
        ),
    )
    scope: RetrievalScope = Field(
        default=RetrievalScope.ALL,
        description=(
            "Retrieval scope that narrows the candidate set before "
            'relevance ranking. Default "all" applies no scope filter.'
        ),
    )
    filters: RetrievalFilters | None = Field(
        default=None,
        description="Metadata filters applied before retrieval.",
    )
    document_id: DocumentIdStr | None = Field(
        default=None,
        description=(
            "Target document for deterministic extraction. Required for deterministic mode."
        ),
    )
    heading_path: str | None = Field(
        default=None,
        description=(
            "Heading hierarchy path for deterministic extraction (e.g., "
            '"Section 3 > Definitions > Normalization"). Required for '
            "deterministic mode, and refused outside it. The empty string "
            "addresses the text under no heading. A catalog-only "
            "target refuses it on the target axis, naming documents as "
            "the target that takes one."
        ),
    )
    limit: int = Field(
        default=10,
        ge=0,
        le=100,
        description=(
            "Maximum number of results to return. In catalog mode, 0 asks "
            "for the count alone: the response carries total_available and "
            "no results. Other modes, and the facets target, refuse 0."
        ),
    )
    offset: int = Field(
        default=0,
        ge=0,
        description=(
            "Number of results to skip before returning. Used with limit "
            "for pagination in catalog mode. Ignored by other modes."
        ),
    )
    use_hybrid: bool = Field(
        default=True,
        description=(
            "Enable hybrid retrieval (vector + BM25 fusion) in semantic "
            "mode. Valuable when queries contain both natural language and "
            "specific identifiers. Set to false for pure vector similarity "
            "search."
        ),
    )
    use_abstract_prefilter: bool = Field(
        default=True,
        description=(
            "Enable two-pass abstract-boosted retrieval. When "
            "true, documents whose semantic abstract matches the query "
            "receive a score boost above documents whose abstract does not "
            "match. Applies to semantic and keyword modes. Documents "
            "without abstracts are not excluded. Set to false for pure "
            "content-only relevance ranking."
        ),
    )
    include_abstracts: bool = Field(
        default=False,
        description=(
            "When true, include the `semantic_abstract` field on each "
            "returned chunk's document record. Off by default because "
            "abstracts are large and inflate the response. Applies to semantic and keyword modes."
        ),
    )
    min_relevance: float | None = Field(
        default=None,
        description=(
            "Minimum relevance score (0.0-1.0) required for a chunk to "
            "appear in results. Null (default) applies no threshold. "
            "Suppresses weak matches after ranking and before limit is "
            "applied, so fewer results than the limit may return."
        ),
    )
    sort_by: CatalogSortKey | None = Field(
        default=None,
        description=(
            "Sort key for catalog mode results. Optional. Default when "
            "omitted: active lifecycle first, then document_date descending. "
            "Ignored by other retrieval modes. Ties are broken by document "
            "id, so the order is total and paging a filtered set returns each "
            "document exactly once. tier3:<field> sorts on a scalar "
            "typed-metadata field, documents lacking it last; a string "
            "field declared format: date or date-time sorts chronologically, "
            "a value outside the format last; the sort is refused "
            "(invalid_parameter) where doc_types in scope declare it in "
            "different formats."
        ),
    )
    sort_order: SortOrder | None = Field(
        default=None,
        description=(
            "Sort direction for catalog mode results. Optional. Defaults to "
            "ascending when sort_by is specified. Ignored by other modes."
        ),
    )
    target: RetrievalTarget = Field(
        default=RetrievalTarget.DOCUMENTS,
        description=(
            "Selects what the query enumerates: documents (default), "
            'edges, or facets. "edges" and "facets" both require '
            "mode=catalog, and supply it themselves when no mode is "
            'given. "edges" takes only edge filter keys (source_id, '
            'target_id, edge_type); "facets" takes only document filter '
            "keys and rejects non-default pagination and payload-shape "
            "parameters (limit, offset, sort_by, sort_order, "
            "response_mode). Other mode/parameter combinations are "
            "rejected via mode_parameter_mismatch."
        ),
    )
    response_mode: ResponseMode | None = Field(
        default=None,
        description=(
            "Payload depth by target and "
            "mode: (edges) `light` returns identity columns only "
            "(edge_id, endpoints, edge_type); `full` carries the "
            "complete envelope, including created_at; default obeys a "
            ">5-results threshold rule. (documents+catalog) `light` returns a stripped "
            "DocumentSummaryLight; `full` returns the full "
            "DocumentSummary; the threshold rule does NOT apply -- "
            "default is full-equivalent. (documents+semantic/keyword) "
            "`light` suppresses chunk_content; `full` includes it. "
            "(documents+deterministic) ignored; deterministic always "
            "returns chunk content. Document rows carry an opaque "
            "`version_token`: compare for equality, not order, to find "
            "changes."
        ),
    )
    facet_fields: list[FacetFieldRef] | None = Field(
        default=None,
        min_length=1,
        description=(
            "Facet fields to aggregate for the facets target. Any "
            "subset of the enumerated fields. Null (default) aggregates "
            "doc_type, lifecycle_status, source_type, pipeline_status "
            "and tags. Rows return in that fixed field order regardless of "
            "the order given here. tier3:<field> counts a typed-metadata "
            "field over the doc_types declaring it as a scalar or a list of "
            "scalars, a list once per value as tags are, its rows following "
            "the fixed ones; absent_count "
            "reports documents lacking it. Not valid for other targets."
        ),
    )
    facet_value_limit: int | None = Field(
        default=None,
        ge=1,
        description=(
            "Per-field cap on the number of facet values returned for "
            "the facets target, keeping the top values by descending "
            "count then value. Minimum 1. Null (default) applies the "
            "built-in cap of 50. Each row's total_distinct reports the "
            "true distinct-value count regardless of the cap, so "
            "truncation is always detectable; to read a full "
            "vocabulary, re-call with facet_value_limit set to the "
            "reported total_distinct. This is the parameter the facets "
            "budget hint recommends lowering when the serialized "
            "response exceeds the MCP inline ceiling. Not valid for "
            "other targets."
        ),
    )

    @model_validator(mode="before")
    @classmethod
    def _resolve_mode_from_target(cls, data: object) -> object:
        """Fill in the mode a catalog-only target already determined.

        ``edges`` and ``facets`` are defined under catalog mode and no
        other, so a request naming one of them has nothing left to choose
        on the mode axis. Requiring the caller to restate a value the
        target has already fixed makes the natural first call fail on a
        redundancy, so the value is resolved here instead. Only the
        redundancy is removed; no judgment is exercised, because the
        accepted set on that axis has one member.

        A mode the caller supplied is never touched, whatever it says. A
        non-catalog one falls through to
        ``_reject_mode_parameter_mismatch`` and is refused there, so a
        wrong call is still reported rather than quietly repaired.

        Absent and ``None`` are treated alike. The two request surfaces
        express "not supplied" differently -- HTTP omits the key from the
        body, while the MCP tool forwards every parameter it declares and
        so passes an explicit ``None`` -- and keying on key presence alone
        would resolve on one surface and refuse on the other. Where no
        resolution applies, a ``None`` is therefore dropped rather than
        passed along: the field default answers an absent key, and a
        ``None`` left in place would instead fail enum validation and
        report a malformed mode the caller never wrote.

        Runs before field validation, which is what makes the distinction
        available at all: the semantic default has not yet been applied,
        so an unsupplied mode is still distinguishable from a supplied
        one. The cost of running that early is that the target has not
        been validated either and may be any JSON value, so the lookup is
        guarded on the one type it can answer for. An unhashable target
        would otherwise raise out of model validation as a TypeError
        rather than a ValidationError, which the HTTP surface reports as
        a server error for what is a malformed request. Anything not a
        string falls through to the field's own enum validation, which
        rejects it in the ordinary way. A bare string over JSON and an
        enum member from Python both pass the guard and compare equal,
        because the target enum subclasses str.
        """
        if not isinstance(data, dict) or data.get("mode") is not None:
            return data
        target = data.get("target")
        if isinstance(target, str) and target in _CATALOG_ONLY_TARGETS:
            return {**data, "mode": RetrievalMode.CATALOG}
        if "mode" in data:
            return {k: v for k, v in data.items() if k != "mode"}
        return data

    @model_validator(mode="after")
    def _reject_mode_parameter_mismatch(self) -> "DiscoverRequest":
        """Reject parameter/mode combinations that have no defined semantics.
        Required-but-absent cases (e.g., semantic mode without
        ``query``) are still handled at the service layer via
        ``MissingFieldError`` to preserve the existing ``missing_*`` typed
        codes. This validator only catches the inverse case: a parameter is
        set that is not valid for the chosen mode or for the chosen target.

        Raises a ``PydanticCustomError`` carrying ``mode_parameter_mismatch``
        as the error type plus the structured detail. The translator in
        ``sage.api.errors`` builds the public-facing
        ``ModeParameterMismatchError`` SAGEError from it. This indirection
        respects the "models are a leaf layer" import-linter contract:
        sage.models cannot import from sage.api.

        **The message written here is the one the caller receives.** Pydantic
        renders it into the error's ``msg`` with the ``ctx`` placeholders
        substituted, and the translator carries that rendering across
        unchanged rather than composing a second sentence from the context
        fields. A branch is therefore free to state its constraint in the
        terms it actually enforces -- a target, a filter-key set -- without
        that wording being replaced downstream by one about ``mode``.

        ``ctx`` reports both axes' current values (``mode``, ``target``) and
        the ``forbidden_param``, then the allowed set for whichever axis the
        branch constrains: ``allowed_modes`` where the parameter needs a
        different mode, ``allowed_targets`` where it needs a different
        target. Exactly one of the two, because naming a set on the axis the
        constraint is not on would describe a change that does not lift the
        rejection. ``key`` rides the filter-key branches as an input to their
        message template; the translator keeps it out of the published
        envelope.
        """
        # Runs ahead of the mode-axis branches because on a catalog-only
        # target they answer the wrong question. Each names the modes that
        # would accept the parameter, and the target refuses every one of
        # them, so following the advice trades this rejection for the
        # target's own -- whose advice is catalog, where the caller
        # started. The pair is a loop that never names the exit. Reported
        # on the target axis it does: drop the parameter, or enumerate
        # documents. Both parameters that reach a mode-axis branch are
        # covered; every other one the catalog-only targets refuse is
        # already reported on the target axis further down.
        if self.mode == RetrievalMode.CATALOG and self.target in _CATALOG_ONLY_TARGETS:
            for name in ("query", "heading_path"):
                if getattr(self, name) is not None:
                    raise PydanticCustomError(
                        "mode_parameter_mismatch",
                        (
                            "Parameter '{forbidden_param}' is not valid for "
                            "target '{target}'. Allowed: documents only."
                        ),
                        {
                            "mode": self.mode.value,
                            "target": self.target.value,
                            "forbidden_param": name,
                            "allowed_targets": [RetrievalTarget.DOCUMENTS.value],
                        },
                    )

        if self.mode != RetrievalMode.DETERMINISTIC and self.heading_path is not None:
            raise PydanticCustomError(
                "mode_parameter_mismatch",
                (
                    "Parameter 'heading_path' is not valid for mode "
                    "'{mode}'. Allowed: deterministic only."
                ),
                {
                    "mode": self.mode.value,
                    "target": self.target.value,
                    "forbidden_param": "heading_path",
                    "allowed_modes": [RetrievalMode.DETERMINISTIC.value],
                },
            )
        # Only the two scoring modes consume a query. Catalog enumerates by
        # filter and deterministic extracts by heading path, and neither
        # reads the field -- so accepting one there returned the whole
        # filtered set as though it had been searched, with nothing in the
        # response to say the query had been dropped.
        if self.query is not None and self.mode not in (
            RetrievalMode.SEMANTIC,
            RetrievalMode.KEYWORD,
        ):
            raise PydanticCustomError(
                "mode_parameter_mismatch",
                ("Parameter 'query' is not valid for mode '{mode}'. Allowed: semantic, keyword."),
                {
                    "mode": self.mode.value,
                    "target": self.target.value,
                    "forbidden_param": "query",
                    "allowed_modes": [
                        RetrievalMode.SEMANTIC.value,
                        RetrievalMode.KEYWORD.value,
                    ],
                },
            )

        # Target=edges is valid only with mode=catalog.
        if self.target == RetrievalTarget.EDGES and self.mode != RetrievalMode.CATALOG:
            raise PydanticCustomError(
                "mode_parameter_mismatch",
                ("Target 'edges' is not valid for mode '{mode}'. Allowed: catalog only."),
                {
                    "mode": self.mode.value,
                    "target": self.target.value,
                    "forbidden_param": "target",
                    "allowed_modes": [RetrievalMode.CATALOG.value],
                },
            )

        # Target=edges rejects document-only filter keys.
        if self.target == RetrievalTarget.EDGES and self.filters is not None:
            for key in _DOC_ONLY_FILTER_KEYS:
                if getattr(self.filters, key) not in (None, [], {}):
                    raise PydanticCustomError(
                        "mode_parameter_mismatch",
                        (
                            "Filter key 'filters.{key}' is not valid for "
                            "target 'edges'. Allowed filter keys: "
                            "source_id, target_id, edge_type."
                        ),
                        {
                            "mode": self.mode.value,
                            "target": self.target.value,
                            "forbidden_param": f"filters.{key}",
                            "allowed_targets": [
                                RetrievalTarget.DOCUMENTS.value,
                                RetrievalTarget.FACETS.value,
                            ],
                            "key": key,
                        },
                    )

        # Target=documents rejects edge-only filter keys.
        if self.target == RetrievalTarget.DOCUMENTS and self.filters is not None:
            for key in _EDGE_ONLY_FILTER_KEYS:
                if getattr(self.filters, key) is not None:
                    raise PydanticCustomError(
                        "mode_parameter_mismatch",
                        (
                            "Filter key 'filters.{key}' is not valid for "
                            "target 'documents'. Use ``target=\"edges\"`` "
                            "for edge enumeration."
                        ),
                        {
                            "mode": self.mode.value,
                            "target": self.target.value,
                            "forbidden_param": f"filters.{key}",
                            "allowed_targets": [RetrievalTarget.EDGES.value],
                            "key": key,
                        },
                    )

        # Facet-only request parameters have no semantics for the
        # document and edge targets; explicitly non-null values are
        # rejected rather than silently ignored, so a mis-targeted call
        # cannot return an unconstrained result unannounced.
        if self.target != RetrievalTarget.FACETS:
            for name, value in (
                ("facet_fields", self.facet_fields),
                ("facet_value_limit", self.facet_value_limit),
            ):
                if value is not None:
                    raise PydanticCustomError(
                        "mode_parameter_mismatch",
                        ("Parameter '{forbidden_param}' is valid only for target 'facets'."),
                        {
                            "mode": self.mode.value,
                            "target": self.target.value,
                            "forbidden_param": name,
                            "allowed_targets": [RetrievalTarget.FACETS.value],
                        },
                    )

        # Target=edges rejects doc-only request parameters. Only
        # explicitly non-default values are flagged so callers can leave
        # the other knobs alone without triggering this branch.
        if self.target == RetrievalTarget.EDGES:
            for name, default, allowed_targets in _EDGE_FORBIDDEN_PARAMS:
                if getattr(self, name) != default:
                    raise PydanticCustomError(
                        "mode_parameter_mismatch",
                        ("Parameter '{forbidden_param}' is not valid for target 'edges'."),
                        {
                            "mode": self.mode.value,
                            "target": self.target.value,
                            "forbidden_param": name,
                            "allowed_targets": allowed_targets,
                        },
                    )

        # Target=facets is valid only with mode=catalog.
        if self.target == RetrievalTarget.FACETS and self.mode != RetrievalMode.CATALOG:
            raise PydanticCustomError(
                "mode_parameter_mismatch",
                ("Target 'facets' is not valid for mode '{mode}'. Allowed: catalog only."),
                {
                    "mode": self.mode.value,
                    "target": self.target.value,
                    "forbidden_param": "target",
                    "allowed_modes": [RetrievalMode.CATALOG.value],
                },
            )

        # Target=facets aggregates document metadata, so document-only
        # filter keys are allowed and edge-only filter keys are not.
        if self.target == RetrievalTarget.FACETS and self.filters is not None:
            for key in _EDGE_ONLY_FILTER_KEYS:
                if getattr(self.filters, key) is not None:
                    raise PydanticCustomError(
                        "mode_parameter_mismatch",
                        (
                            "Filter key 'filters.{key}' is not valid for "
                            "target 'facets'. Allowed filter keys: "
                            "doc_type, project, lifecycle_status, tags, "
                            "document_ids, pipeline_status, source_type, "
                            "tier3_metadata."
                        ),
                        {
                            "mode": self.mode.value,
                            "target": self.target.value,
                            "forbidden_param": f"filters.{key}",
                            "allowed_targets": [RetrievalTarget.EDGES.value],
                            "key": key,
                        },
                    )

        # Target=facets rejects every parameter without facet semantics,
        # including the pagination and payload-shape knobs: a facets
        # response carries at most one row per facet field, bounded by
        # the facet field set rather than the corpus, so limit, offset,
        # sort, and response_mode have nothing to act on. Only
        # explicitly non-default values are flagged so callers can
        # leave the other knobs alone without triggering this branch.
        if self.target == RetrievalTarget.FACETS:
            for name, default, allowed_targets in _FACET_FORBIDDEN_PARAMS:
                if getattr(self, name) != default:
                    raise PydanticCustomError(
                        "mode_parameter_mismatch",
                        ("Parameter '{forbidden_param}' is not valid for target 'facets'."),
                        {
                            "mode": self.mode.value,
                            "target": self.target.value,
                            "forbidden_param": name,
                            "allowed_targets": allowed_targets,
                        },
                    )

        # A zero limit is the count-only request, which catalog answers from
        # a count taken independently of the page. The other modes derive
        # their results by ranking or extraction, so a zero-row page there
        # would be an empty answer rather than a count. The facets target
        # has already refused any limit above.
        if self.limit == 0 and self.mode != RetrievalMode.CATALOG:
            raise PydanticCustomError(
                "mode_parameter_mismatch",
                ("Parameter 'limit' may be 0 only in catalog mode, not '{mode}'."),
                {
                    "mode": self.mode.value,
                    "target": self.target.value,
                    "forbidden_param": "limit",
                    "allowed_modes": [RetrievalMode.CATALOG.value],
                },
            )

        return self


class DiscoverHit(BaseModel):
    """A single retrieval result. Fields populated depend on the retrieval mode."""

    document: DocumentSummary | DocumentSummaryLight = Field(
        description=(
            "Compact summary of the matching document. Returns "
            "DocumentSummaryLight (stripped) when the request set "
            '`target="documents", mode="catalog", response_mode="light"`, '
            "and on the same target and mode when `response_mode` was "
            "left unset and the full shape would have exceeded the MCP "
            "inline ceiling; the response's `hints` names that degrade. "
            "DocumentSummary (full) otherwise."
        )
    )
    chunk_content: str | None = Field(
        default=None,
        description=(
            "Retrieved text content. For semantic mode, the matching chunk. "
            "For deterministic mode, the extracted content at the specified "
            "heading path. In semantic and keyword modes, an excerpt when "
            "the response's `hints.reason` is `scored_response_excerpted`: "
            "the chunk's first `hints.excerpt_chars` characters. A "
            "deterministic request for the hit's document and "
            "`heading_path` returns it whole; where the hit's "
            "`heading_path` is null, the passage is text under no heading -- "
            "the whole body of a document with no headings, or the text "
            "before a document's first heading -- which a deterministic "
            "request or `read_section` returns whole for an empty "
            "`heading_path`."
        ),
    )
    heading_path: str | None = Field(
        default=None,
        description=(
            "Heading hierarchy path of the retrieved chunk (e.g., "
            '"Section 3 > Definitions > Normalization"). Null where the '
            "hit carries no chunk, and where the chunk is text under no "
            "heading."
        ),
    )
    relevance_score: float | None = Field(
        default=None,
        description=(
            "Relevance score (semantic mode only). Higher is more relevant. "
            "Scale depends on the retrieval implementation."
        ),
    )
    matched_chunk_count: int | None = Field(
        default=None,
        description=(
            "Number of sections of this document that matched the query. "
            "Present in semantic and keyword modes. A section the index stores "
            "as several passages counts once, however many of them matched. A "
            "document with many matching sections is a stronger hit than one "
            "with a single match at a similar peak score. Useful as a reranking "
            "signal. Zero when the document matched through its document-level "
            "text alone, which is not a section."
        ),
    )

    available_passage_count: int | None = Field(
        default=None,
        ge=0,
        description="Established readable authored passage count; null when unknown.",
    )
    keyword_indexed_passage_count: int | None = Field(
        default=None,
        ge=0,
        description="Established keyword indexed authored passage count; null when unknown.",
    )
    embedded_passage_count: int | None = Field(
        default=None,
        ge=0,
        description=(
            "Established authored passages with genuine embedding evidence; null when unknown."
        ),
    )
    matched_passage_count: int | None = Field(
        default=None,
        ge=0,
        description=(
            "Matching stored authored passages, independent of section count; "
            "document surface hits count zero."
        ),
    )

    @classmethod
    def from_summary(
        cls,
        document: "DocumentSummary | DocumentSummaryLight",
        *,
        chunk_content: str | None = None,
        heading_path: str | None = None,
        relevance_score: float | None = None,
        matched_chunk_count: int | None = None,
        matched_passage_count: int | None = None,
    ) -> "DiscoverHit":
        """Build a DiscoverHit from a DocumentSummary plus optional chunk fields.

        Single owner of the DocumentSummary → DiscoverHit projection per the *CAS
        Projection-Point Audit Conventions* steering document (cas vault,
        doc_type=steering_document). The exhaustive-fields test
        ``test_from_summary_populates_every_discover_hit_field`` in
        ``tests/sage/test_retrieval.py`` fails closed if a field is added to
        DiscoverHit but not wired through this factory.

        ``document`` accepts either the full ``DocumentSummary`` or the
        stripped ``DocumentSummaryLight``. The light variant is
        only returned by the catalog+documents+response_mode=light path;
        every other path supplies a full ``DocumentSummary``.
        """
        counts = {}
        for field, dimension in (
            ("available_passage_count", "projection"),
            ("keyword_indexed_passage_count", "keyword_indexing"),
            ("embedded_passage_count", "passage_embeddings"),
        ):
            counts[field] = next(
                (
                    c.represented
                    for c in getattr(
                        document.processing_coverage,
                        dimension,
                    ).counts
                    if c.unit == "passages"
                ),
                None,
            )
        return cls(
            document=document,
            chunk_content=chunk_content,
            heading_path=heading_path,
            relevance_score=relevance_score,
            matched_chunk_count=matched_chunk_count,
            matched_passage_count=matched_passage_count,
            **counts,
        )


class EdgeHit(BaseModel):
    """A single edge enumeration result.

    Returned by ``search`` when ``target="edges"``. Field
    population depends on ``response_mode``: ``light`` returns only
    identity columns (``edge_id``, ``source_id``, ``target_id``,
    ``edge_type``); ``full`` returns the complete envelope including
    anchor versions, rationale, and retraction state.

    Retraction-state fields disambiguate two perspectives:
    - ``retracted_edge_id`` is the native column on ``retracts``-type
      rows: when this row is itself a retracts edge, this field carries
      the id of the edge being disclaimed.
    - ``retracted_at`` and ``retracted_by_edge_id`` are computed via
      LEFT JOIN: when this row is a non-retracts edge that has been
      disclaimed by a later ``retracts`` edge, these fields carry the
      timestamp and id of the earliest disclaiming edge.

    Either set may be populated independently; non-retracted regular
    edges have all three retraction fields null.
    """

    edge_id: EdgeIdStr = Field(description="UUID of this edge row.")
    source_id: DocumentIdStr = Field(description="Source document id.")
    target_id: DocumentIdStr | None = Field(
        default=None,
        description=("Target document id. Null for retracts-type edges (CAS-ADR-017)."),
    )
    edge_type: str = Field(description='Edge type (e.g., "references", "retracts").')
    source_valid_from_version: str | None = Field(
        default=None,
        description="Source-chain anchor version (CAS-ADR-017). Omitted in light mode.",
    )
    target_valid_from_version: str | None = Field(
        default=None,
        description="Target-chain anchor version (CAS-ADR-017). Omitted in light mode.",
    )
    rationale: str | None = Field(
        default=None,
        description="Human or machine rationale for this edge. Omitted in light mode.",
    )
    rationale_kind: str | None = Field(
        default=None,
        description=(
            "Typed provenance discriminator (manual, version_chain, "
            "references_mention, filename_code_match). Omitted in light mode."
        ),
    )
    retracted_edge_id: EdgeIdStr | None = Field(
        default=None,
        description=(
            "Native column. Populated only on retracts-type rows; carries "
            "the id of the edge being disclaimed by this retracts edge. "
            "Omitted in light mode."
        ),
    )
    retracted_at: datetime | None = Field(
        default=None,
        description=(
            "Computed. When this edge (a non-retracts row) has been "
            "disclaimed by a later retracts edge, carries the timestamp "
            "of the earliest disclaiming edge. Null when this edge is "
            "still live. Omitted in light mode."
        ),
    )
    retracted_by_edge_id: EdgeIdStr | None = Field(
        default=None,
        description=(
            "Computed. The edge_id of the earliest retracts edge that "
            "disclaims this row. Null when this edge is still live. "
            "Omitted in light mode."
        ),
    )
    created_by: str | None = Field(
        default=None,
        description=(
            "Who created this edge, recorded as a document's created_by is: the "
            "authenticated principal where the request authenticated, otherwise "
            "the writer the operation recorded, or the vault owner. Null for an "
            "edge written outside a request, and on edges created before edge "
            "attribution was recorded. Omitted in light mode."
        ),
    )
    created_by_name: str | None = Field(
        default=None,
        description=(
            "The creating user's display name as their token carried it when the "
            "edge was written: a snapshot, never a key, recorded as a document's "
            "created_by_name is. Null wherever that is, and wherever created_by is. "
            "Omitted in light mode."
        ),
    )
    created_client: str | None = Field(
        default=None,
        description=(
            "The client application the edge's creating request came through, "
            "recorded as a document's created_client is. Verified; no parameter "
            "sets it. Null where created_by is null or the request did not "
            "authenticate. Omitted in light mode."
        ),
    )
    created_agent: AssertedAgent | None = Field(
        default=None,
        description=(
            "The agent that created this edge, asserted as a document's "
            "created_agent is. Never verified. Null where no agent was named. "
            "Omitted in light mode."
        ),
    )
    created_at: datetime | None = Field(
        default=None,
        description=(
            "When this edge was created, as recorded at the write. Every edge "
            "carries one. Omitted in light mode."
        ),
    )


class FacetHit(BaseModel):
    """A single facet aggregation result.

    Returned by ``search`` when ``target="facets"``: one row per
    requested facet field, carrying the field's top distinct values
    with matching-document counts plus the true distinct-value total.
    The row count is fixed by the facet field set and each value map is
    capped, so the number of values returned stays bounded regardless of
    how many documents the vault holds or how densely they are tagged.
    That bound is denominated in values, not bytes; when the serialized
    response nonetheless exceeds the MCP inline ceiling the response
    carries a facets budget hint naming a smaller facet_value_limit.
    """

    field: str = Field(
        description=(
            "The faceted document metadata field. One of the fixed facet "
            "field set: doc_type, lifecycle_status, source_type, "
            "pipeline_status, tags, or a write-provenance field. An agent "
            "field counts agents by name. A typed-metadata field reads "
            "tier3:<field>, as requested."
        )
    )
    values: dict[str, int] = Field(
        description=(
            "Distinct non-null values of the field mapped to the count "
            "of matching documents, ordered by descending count and then "
            "by value, capped to the top facet_value_limit entries (50 "
            "when unset). Fewer entries than total_distinct means the "
            "enumeration was truncated. Documents where the field is "
            "null are excluded from the value counts but still counted "
            "in the response's total_available; tag counts may sum above "
            "it (multi-tag documents) or below it (untagged documents). "
            "Empty when no matching document carries the field."
        )
    )
    total_distinct: int = Field(
        description=(
            "True count of the field's distinct non-null values within "
            "the filter slice, computed before the value cap is applied. "
            "Truncation occurred exactly when this exceeds the entry "
            "count of values. Counts distinct values, unlike the "
            "response's total_available, which counts matching "
            "documents."
        )
    )
    labels: dict[str, str] | None = Field(
        default=None,
        description=(
            "On a created_by or last_modified_by row, each key in values "
            "mapped to its latest display name in the vault, or to itself "
            "when it has none. Null on every other row."
        ),
    )
    absent_count: int | None = Field(
        default=None,
        description=(
            "On a tier3:<field> row, the documents of the doc_types "
            "declaring the field as a scalar or a list of scalars, within "
            "the filter slice, whose field is "
            "absent or null. Null on every other row."
        ),
    )


class DiscoverResponse(BaseModel):
    mode: RetrievalMode = Field(description="The retrieval mode that produced these results.")
    target: RetrievalTarget = Field(
        default=RetrievalTarget.DOCUMENTS,
        description=(
            'The result row type. "documents" (default) yields '
            'DiscoverHit rows; "edges" yields EdgeHit rows; "facets" '
            "yields FacetHit rows. Consumers switch on this field to "
            "know how to read `results`."
        ),
    )
    results: list[DiscoverHit] | list[EdgeHit] | list[FacetHit] = Field(
        description=(
            "Retrieval hits, ordered by descending relevance "
            "(semantic/keyword) or by sort_by (catalog) for documents; "
            "ordered by edge created_at DESC for edges; one FacetHit "
            "row per requested facet field for facets. Row type is "
            "discriminated by `target`. "
            "Both orderings are total -- ties broken by document id for "
            "documents, by edge id for edges -- so paging returns each row "
            "exactly once."
        )
    )
    total_available: int = Field(
        description=(
            "Total number of results available (before pagination). May be "
            'approximate for semantic mode. For target="facets", the '
            "count of documents matching the filters (the facet "
            "denominator)."
        )
    )
    hints: dict[str, object] | None = Field(
        default=None,
        description=(
            "Optional retrieval hints surfaced to the caller. Null when "
            "no hints apply. Empty-result hints (semantic and keyword "
            "modes): `total_before_filtering`, plus `active_filters` and "
            "`scope` when applicable. Budget hint (fires when the "
            "serialized response exceeds the MCP inline ceiling and "
            "neither the catalog light shape nor a scored excerpt would "
            "fit): "
            '`reason="response_exceeds_inline_budget"`, '
            "`response_size_bytes`, `budget_bytes`, `recommended_limit` "
            "(re-page at this limit to fit inline; advisory in semantic "
            "and keyword modes, where a smaller page can rank a "
            "different set). Scored excerpt hint (fires instead of the "
            "above in semantic and keyword modes when the response "
            "exceeds the ceiling but cutting its longest passages fits, "
            "on a request that left `response_mode` unset): "
            '`reason="scored_response_excerpted"`, '
            "`full_response_size_bytes`, `budget_bytes`, `excerpt_chars` "
            "(every `chunk_content` longer than this many characters is "
            "cut to its first `excerpt_chars`, never fewer than 200) and "
            "`excerpted_count` (how many were cut). No `recommended_limit` "
            "accompanies it: the excerpted response fits. Catalog degrade hint "
            "(fires instead of the above when the full shape exceeds the "
            "ceiling but the light shape fits, on a documents-target "
            "catalog request that left `response_mode` unset): "
            '`reason="catalog_response_degraded_to_light"`, '
            "`full_response_size_bytes`, `budget_bytes`, "
            '`response_mode="light"` and `carried_shape` naming the row '
            "model delivered, so light rows are never mistaken for the "
            "full projection. No `recommended_limit` accompanies it: the "
            "degraded response fits, so there is no re-page to name. "
            "Facets budget hint "
            "(same trigger, on the facets target, which rejects "
            'limit): `reason="facets_response_exceeds_inline_budget"`, '
            "`response_size_bytes`, `budget_bytes`, and "
            "`recommended_facet_value_limit` (re-call at this cap to fit "
            "inline), the last omitted when no cap below the one in "
            "force would help. Provenance resolution hint (fires when a "
            "created_by or last_modified_by filter value matched a display "
            "name, or matched neither a key nor a name): "
            "`provenance_resolution`, keyed by field, each entry carrying "
            "`value`, the matched `keys`, `ambiguous` when it matched "
            "more than one key, and `nearest_names` when nothing matched. "
            "Vocabulary warnings "
            "(all modes): `warnings`, a list of advisories naming any "
            "filter value outside this vault's configured doc_type or "
            "lifecycle_status vocabulary, and any ambiguous or unmatched "
            "principal name. Absent when every filter value is recognized."
        ),
    )
    read_meta: ReadMeta = Field(
        default_factory=ReadMeta.bodiless,
        description="Self-describing read markers (CAS-ADR-039).",
    )


# ---------------------------------------------------------------------------
# Utility models
# ---------------------------------------------------------------------------


class ExportProjectionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    output_path: str = Field(
        description=(
            "File path to write the projection Markdown file. Resolved "
            "relative to the vault's storage_root."
        )
    )


class ExportProjectionResponse(BaseModel):
    warnings: list[str] | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description=_RESPONSE_WARNINGS_DESCRIPTION,
    )
    processing_coverage: ProcessingCoverage = Field(
        default_factory=ProcessingCoverage,
        description=(
            "System-owned achieved processing coverage; "
            "unknown evidence does not imply completeness."
        ),
    )
    document_id: DocumentIdStr = Field(description="The document whose projection was exported.")
    output_path: str = Field(description="Absolute path where the projection file was written.")


class ReadProjectionResponse(BaseModel):
    processing_coverage: ProcessingCoverage = Field(
        default_factory=ProcessingCoverage,
        description=(
            "System-owned achieved processing coverage; "
            "unknown evidence does not imply completeness."
        ),
    )
    document_id: DocumentIdStr = Field(description="Id of the document whose projection was read.")
    title: str = Field(description="Human-readable title of the document.")
    version_label: str | None = Field(
        default=None,
        description="Caller-supplied version label for the document, when set; null otherwise.",
    )
    lifecycle_status: str = Field(description="Current lifecycle state of the document.")
    doc_type: str | None = Field(
        default=None,
        description=(
            "Vault-domain document type from the doc_types vocabulary; null when not classified."
        ),
    )
    source_path: str = Field(description="Vault-local path to the document's source file.")
    projection_text: str | None = Field(
        default=None,
        description=(
            "Full canonical projection text reassembled from stored chunks. "
            "Populated when the read returns the projection inline. Null when "
            "the caller supplied write_to_path and the projection bytes were "
            "delivered to disk instead."
        ),
    )
    written_to: str | None = Field(
        default=None,
        description=(
            "Absolute path where SAGE wrote the projection text. Populated "
            "only when the request specified write_to_path. Equals the "
            "caller-supplied value."
        ),
    )
    content_size: int | None = Field(
        default=None,
        description=(
            "Byte count of the projection text written to disk. Populated "
            "only when the request specified write_to_path."
        ),
    )
    warnings: list[str] | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description=_RESPONSE_WARNINGS_DESCRIPTION,
    )
    read_meta: ReadMeta = Field(
        default_factory=ReadMeta.bodiless,
        description="Self-describing read markers (CAS-ADR-039).",
    )

    @classmethod
    def from_document(cls, doc: "Document", projection_text: str) -> "ReadProjectionResponse":
        """Build a ReadProjectionResponse from a Document plus projection text.

        Single owner of the Document → ReadProjectionResponse projection per the
        *CAS Projection-Point Audit Conventions* steering document (cas vault,
        doc_type=steering_document). The exhaustive-fields test
        ``test_from_document_populates_every_read_projection_response_field``
        in ``tests/sage/test_utilities.py`` fails closed if a field is added
        to ReadProjectionResponse but not wired through this factory --
        except the optional ``written_to`` / ``content_size`` delivery
        fields, which are populated by the service layer's write_to_path
        branch (UtilitiesService.read_projection), not the factory.
        """
        projection_status, projection_recovery = ReadMeta.projection_freshness(doc)
        return cls(
            processing_coverage=doc.processing_coverage,
            document_id=doc.id,
            title=doc.title,
            version_label=doc.version_label,
            lifecycle_status=doc.lifecycle_status,
            doc_type=doc.doc_type,
            source_path=doc.source_path,
            projection_text=projection_text,
            read_meta=ReadMeta(
                success=True,
                body_present=bool(projection_text),
                body_length=len(projection_text),
                projection_status=projection_status,
                projection_recovery=projection_recovery,
            ),
        )


class ReadSectionResponse(BaseModel):
    processing_coverage: ProcessingCoverage = Field(
        default_factory=ProcessingCoverage,
        description=(
            "System-owned achieved processing coverage; "
            "unknown evidence does not imply completeness."
        ),
    )
    document_id: DocumentIdStr = Field(description="Id of the document whose section was read.")
    title: str = Field(description="Human-readable title of the document.")
    heading_path: str = Field(description="Heading-path prefix that scoped the section read.")
    chunk_count: int = Field(
        description=(
            "Number of sections matched by the heading_path prefix. A section the "
            "index stores as several passages counts once."
        )
    )
    section_text: str = Field(description="Concatenated text of all chunks under the heading path.")
    warnings: list[str] | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description=_RESPONSE_WARNINGS_DESCRIPTION,
    )
    read_meta: ReadMeta = Field(
        default_factory=ReadMeta.bodiless,
        description="Self-describing read markers (CAS-ADR-039).",
    )

    @classmethod
    def from_document(
        cls,
        doc: "Document",
        heading_path: str,
        chunk_count: int,
        section_text: str,
    ) -> "ReadSectionResponse":
        """Build a ReadSectionResponse from a Document plus section fields.

        Single owner of the Document → ReadSectionResponse projection per the
        *CAS Projection-Point Audit Conventions* steering document (cas vault,
        doc_type=steering_document). The exhaustive-fields test
        ``test_from_document_populates_every_read_section_response_field`` in
        ``tests/sage/test_utilities.py`` fails closed if a field is added to
        ReadSectionResponse but not wired through this factory.
        """
        projection_status, projection_recovery = ReadMeta.projection_freshness(doc)
        return cls(
            processing_coverage=doc.processing_coverage,
            document_id=doc.id,
            title=doc.title,
            heading_path=heading_path,
            chunk_count=chunk_count,
            section_text=section_text,
            read_meta=ReadMeta(
                success=True,
                body_present=bool(section_text),
                body_length=len(section_text),
                projection_status=projection_status,
                projection_recovery=projection_recovery,
            ),
        )


class ListHeadingsResponse(BaseModel):
    processing_coverage: ProcessingCoverage = Field(
        default_factory=ProcessingCoverage,
        description=(
            "System-owned achieved processing coverage; "
            "unknown evidence does not imply completeness."
        ),
    )
    document_id: DocumentIdStr = Field(description="Id of the document whose headings were listed.")
    title: str = Field(description="Human-readable title of the document.")
    headings: list[str] = Field(
        description=(
            "Distinct heading paths in document order, suitable for passing to read_section."
        )
    )
    warnings: list[str] | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description=_RESPONSE_WARNINGS_DESCRIPTION,
    )
    read_meta: ReadMeta = Field(
        default_factory=ReadMeta.bodiless,
        description=_STAMPED_READ_META_DESCRIPTION,
    )

    @classmethod
    def from_document(cls, doc: "Document", headings: list[str]) -> "ListHeadingsResponse":
        """Build a ListHeadingsResponse from a Document plus heading list.

        Single owner of the Document → ListHeadingsResponse projection per the
        *CAS Projection-Point Audit Conventions* steering document (cas vault,
        doc_type=steering_document). The exhaustive-fields test
        ``test_from_document_populates_every_list_headings_response_field`` in
        ``tests/sage/test_utilities.py`` fails closed if a field is added to
        ListHeadingsResponse but not wired through this factory.
        """
        return cls(
            processing_coverage=doc.processing_coverage,
            document_id=doc.id,
            title=doc.title,
            headings=headings,
        )


class AssertionFailure(BaseModel):
    query: str = Field(description="The assertion query that failed.")
    expected_document_id: DocumentIdStr = Field(
        description="Document ID expected in the top-k results."
    )
    top_k_checked: int = Field(description="How many top results were checked.")
    found: bool = Field(description="Whether the expected document appeared in top-k.")
    actual_rank: int | None = Field(
        default=None,
        description=(
            "Rank at which the expected document appeared, if found outside "
            "the assertion's top-k threshold."
        ),
    )


class RefreshViewsResponse(BaseModel):
    vault_id: VaultIdStr = Field(description="The vault whose views were refreshed.")
    views_generated: int = Field(description="Number of view artifacts regenerated.")


class MigrationReportEntry(BaseModel):
    table: str = Field(
        description="Table name whose schema was altered (e.g., 'documents', 'edges')."
    )
    column: str = Field(description="Column name added to the table by this migration.")


class Tier3UniquenessCollision(BaseModel):
    """One value held by multiple chain heads of the same doc_type.

    Surfaced by the migration scan when a vault's `unique_keys` declaration
    cannot be activated because the existing portfolio violates the
    constraint. Per CAS-ADR-031 §5 the substrate refuses to activate (does
    not auto-resolve, does not flag-and-pass); the operator must resolve
    the collision via renumbering, supersession, or archive-and-recreate
    before the constraint can take effect.
    """

    doc_type: str = Field(description="Document type whose unique_keys declaration was scanned.")
    field: str = Field(description="The tier3_metadata field whose values collided.")
    value: object = Field(description="The colliding value held by more than one chain head.")
    document_ids: list[DocumentIdStr] = Field(
        description=(
            "All chain-head document ids holding this value (length >= 2). "
            "Each id is the head of a distinct supersession chain; resolving "
            "the collision means making all-but-one of these no longer carry "
            "the value."
        )
    )


class Tier3UniquenessActivation(BaseModel):
    """One (doc_type, field) pair whose partial UNIQUE index was created or
    confirmed by the migration."""

    doc_type: str = Field(description="Document type opted into uniqueness.")
    field: str = Field(description="The tier3_metadata field whose values are now unique.")


class SourcePathNormalization(BaseModel):
    """One record whose stored source_path was reduced to its plain form.

    Ingest records a vault-relative source path in one spelling, but records
    written before it did can still hold another -- a `.` segment, a doubled
    separator, or a trailing one. The read side resolves those and the
    write-time guard refuses them, so such a record names a path its own bytes
    cannot be written back to. The migration rewrites the stored value once.
    """

    document_id: DocumentIdStr = Field(
        description="Identifier of the document whose stored source path was rewritten."
    )
    previous_source_path: str = Field(
        description="The spelling the record held before the migration rewrote it."
    )
    normalized_source_path: str = Field(
        description="The plain form the record holds after the migration."
    )
    path_shared_with: list[DocumentIdStr] = Field(
        default_factory=list,
        description=(
            "Other documents that hold the normalized path once this migration "
            "completes -- those that already held it, and those the same pass "
            "rewrote onto it. Empty in the ordinary case. Non-empty means the "
            "rewrite left more than one record naming a single stored file, "
            "which the differing spellings had until now kept apart; the "
            "migration reports it rather than choosing between them."
        ),
    )


class DocumentNotRepaired(BaseModel):
    """One document the migration re-projected from its retained source and could not repair.

    Its stored passages could not be brought to the shape the current adapter
    writes, or the empty-readable-projection mark could not be recorded. Where
    that source is missing, changed or unreadable, no adapter reads its format,
    or it now projects text the mark would deny, the document is left as it is
    and reported here once rather than read on every call.
    """

    document_id: DocumentIdStr = Field(
        description="Identifier of the document the migration could not repair."
    )
    reason: str = Field(
        description=(
            "Why it could not: its retained source differs from the one it was "
            "indexed from, cannot be read or projected, is not recorded, no adapter is "
            "registered for its format, or it now projects text, so the document needs "
            "re-indexing rather than the empty-readable-projection mark."
        )
    )


class MigrationReport(BaseModel):
    vault_id: VaultIdStr = Field(description="Identifier of the vault whose schema was inspected.")
    columns_added: list[MigrationReportEntry] = Field(
        description=(
            "Always empty: the store's schema is provisioned externally, so the "
            "migration applies no column changes. Retained for response shape."
        )
    )
    backfills_applied: list[str] = Field(
        description=(
            "Names of data backfills that were detected as pending and applied. "
            "Empty when no backfills were needed."
        )
    )
    source_paths_normalized: list[SourcePathNormalization] = Field(
        default_factory=list,
        description=(
            "Per-document entries for every record whose stored source path was "
            "reduced to its plain form. Empty when no record held another "
            "spelling. A path that walks out of the vault's source tree has no "
            "plain form inside it and is left as recorded; `verify_vault_source_files` "
            "reports those."
        ),
    )
    documents_not_repaired: list[DocumentNotRepaired] = Field(
        default_factory=list,
        description=(
            "Per-document entries for every document the migration examined to bring "
            "its stored passages to the current shape, or to record that its projection "
            "holds no readable text, and could not, with the reason. "
            "Each is listed on the run that finds it and is not examined again until "
            "its retained source is restored with `restore_vault_source_file` or a "
            "different adapter would read it. A read the source store reported "
            "unavailable, or one that raised an operating-system fault the recorded "
            "path does not itself cause (nothing there, or a directory), is listed and "
            "examined again on the next call; a fault "
            "reported any other way is recorded, and restoring the source clears it. "
            "Empty when every examined document was brought current."
        ),
    )
    tier3_uniqueness_activations: list[Tier3UniquenessActivation] = Field(
        default_factory=list,
        description=(
            "Per-(doc_type, field) entries for each `unique_keys` declaration "
            "whose underlying partial UNIQUE index was created or confirmed by "
            "this migration. Every clean declaration is listed on every call, "
            "including a re-call that changes nothing; empty only when no "
            "`unique_keys` are declared or every declaration collides."
        ),
    )
    tier3_uniqueness_collisions: list[Tier3UniquenessCollision] = Field(
        default_factory=list,
        description=(
            "Per-(doc_type, field, value) entries for every collision that "
            "prevented activation of a `unique_keys` declaration. "
            "Non-empty means at least one declaration is NOT live; the "
            "substrate refuses to activate the constraint while collisions "
            "remain (CAS-ADR-031 §5). The operator resolves via renumber, "
            "supersede, or archive-and-recreate, then re-runs the migration."
        ),
    )


class ReprocessingRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reprocessing_decision: _ReprocessingDecisionStr | None = Field(
        default=None,
        description=(
            "Why this document is processed again once its allowance is spent or "
            "changed, in 512 characters or fewer. Each new reason opens one fresh "
            "allowance for the same source bytes."
        ),
    )


class ReabstractRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    include_pdf: bool = Field(
        default=False,
        description=(
            "When False (default), documents whose source_type is 'pdf' are "
            "skipped: scanned PDFs typically have no extractable text and "
            "reabstract returns a degenerate abstract. When True, PDFs are "
            "included in the worklist."
        ),
    )


class OptimizeContentStoreRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    cleanup_older_than_days: int = Field(
        default=7,
        ge=0,
        description=(
            "Accepted for the port contract; has no effect on the Postgres "
            "binding, whose VACUUM reclaims every eligible dead tuple "
            "regardless of age."
        ),
    )


class OptimizeContentStoreReport(BaseModel):
    vault_id: VaultIdStr = Field(
        description="Identifier of the vault whose content store was optimized."
    )
    cleanup_older_than_days: int = Field(
        ge=0,
        description=(
            "The pruning threshold the operation ran with. Echoes the "
            "request body value (or the 7-day default when no body was "
            "sent) for audit-log alignment."
        ),
    )
    started_at: datetime = Field(
        description="UTC timestamp recorded immediately before the optimize call."
    )
    finished_at: datetime = Field(
        description="UTC timestamp recorded immediately after the optimize call returns."
    )
    pre_bytes: int = Field(
        ge=0,
        description=(
            "Total content-store size (tables plus indexes and toast, summed over every "
            "surface) immediately before optimize was called."
        ),
    )
    post_bytes: int = Field(
        ge=0,
        description="Total content-store size immediately after optimize returned.",
    )
    bytes_reclaimed: int = Field(
        ge=0,
        description=(
            "max(0, pre_bytes - post_bytes). Bounded at zero because optimize can "
            "occasionally leave the store the same size on a near-clean store."
        ),
    )
    pre_versions: int = Field(
        ge=0,
        description=(
            "Dead-tuple count (MVCC row versions pending reclamation) across every "
            "surface before optimize."
        ),
    )
    post_versions: int = Field(
        ge=0,
        description="Dead-tuple count across every surface after optimize.",
    )
    pre_fragments: int = Field(
        ge=0,
        description="Content-store length in pages, summed over every surface, before optimize.",
    )
    post_fragments: int = Field(
        ge=0,
        description="Content-store length in pages, summed over every surface, after optimize.",
    )
    pre_small_fragments: int = Field(
        ge=0,
        description="Free space in pages, summed over every surface, before optimize.",
    )
    post_small_fragments: int = Field(
        ge=0,
        description="Free space in pages, summed over every surface, after optimize.",
    )


class ReabstractReportEntry(BaseModel):
    document_id: DocumentIdStr = Field(
        description="Document id whose reabstract outcome this entry records."
    )
    outcome: ReabstractOutcome = Field(
        description=(
            "Per-document classification (success / skipped_pdf / llm_failure / still_skipped / "
            "timeout / interrupted / dispatch_failed / no_readable_text)."
        )
    )
    error_message: str | None = Field(
        default=None,
        description=(
            "Failure description when outcome is 'llm_failure', 'still_skipped', 'timeout', "
            "'interrupted', or 'dispatch_failed'; null otherwise."
        ),
    )
    elapsed_seconds: float | None = Field(
        default=None,
        description=(
            "Wall-clock seconds from the dispatch attempt until its rejection or the end of the "
            "subsequent wait; null for skipped_pdf and no_readable_text entries (no work was "
            "done)."
        ),
    )


class ReabstractReport(BaseModel):
    vault_id: VaultIdStr = Field(
        description="Identifier of the vault whose deferred abstracts were processed."
    )
    reabstracted_count: int = Field(
        description=(
            "Number of documents whose pipeline_status transitioned to "
            "abstraction_complete by this operation."
        )
    )
    skipped_pdf_count: int = Field(
        description=(
            "Number of source_type=pdf documents excluded because include_pdf "
            "was False. Always 0 when include_pdf is True."
        )
    )
    no_readable_text_count: int = Field(
        default=0,
        description=(
            "Number of documents not dispatched because their recorded coverage says their "
            "projection holds no readable text. Not failures."
        ),
    )
    failed_count: int = Field(
        description=(
            "Number of documents whose reabstract attempt did not reach abstraction_complete."
        )
    )
    entries: list[ReabstractReportEntry] = Field(
        description=(
            "Per-document outcome records. Length equals reabstracted_count + "
            "skipped_pdf_count + no_readable_text_count + failed_count."
        )
    )


class ReabstractStartedResponse(BaseModel):
    status: Literal["reabstract_started"] = Field(
        description=(
            "Fixed discriminator confirming the re-abstraction job was accepted "
            "and dispatched. Always 'reabstract_started'."
        )
    )
    document_id: DocumentIdStr = Field(
        description="Identifier of the document whose abstract is being regenerated."
    )
    dispatched_at: datetime = Field(
        description=(
            "UTC timestamp at which the background re-abstraction job was enqueued. "
            "The abstract is regenerated by that job, not by the call that returned "
            "this response; wait for a terminal pipeline_status on the document to "
            "observe the outcome, as a single bounded wait rather than one status "
            "read per unit of caller work."
        )
    )


class RecomputePipelineStartedResponse(BaseModel):
    status: Literal["recompute_pipeline_started"] = Field(
        description=(
            "Fixed discriminator confirming the document was re-projected and its "
            "indexing and abstraction were dispatched. Always "
            "'recompute_pipeline_started'."
        )
    )
    document_id: DocumentIdStr = Field(
        description="Identifier of the document whose pipeline is being re-run."
    )
    dispatched_at: datetime = Field(
        description=(
            "UTC timestamp at which the re-run began. Indexing and abstraction "
            "finish in a background job, not in the call that returned this "
            "response; wait for a terminal pipeline_status on the document to "
            "observe the outcome, as a single bounded wait rather than one status "
            "read per unit of caller work."
        )
    )


class ReloadVaultResponse(BaseModel):
    vault_id: VaultIdStr = Field(description="Identifier of the reloaded vault.")
    reloaded: Literal[True] = Field(
        description=(
            "Always true. A reload that fails is reported as an error, and the "
            "vault's existing services keep serving."
        )
    )
    document_count: int | None = Field(
        description=(
            "Documents the reloaded vault holds, across every lifecycle state. "
            "Null when the count could not be read after the reload succeeded: "
            "the count is unknown, not zero."
        )
    )


class DriftEntry(BaseModel):
    """Per-edge entry in a DriftReport.

    Surfaced when the recorded `synced_from_*` provenance on a
    `sync_target` / `derived_from` edge no longer matches the current
    head of the source chain (`content_drift`), the chain has advanced
    without content change (`chain_advanced_no_content_change`), the
    edge predates the columns (`recorded_null`), or the source
    chain is forked (`chain_nonlinear`). Hash is the authoritative
    comparator; version label is a display key.
    """

    edge_id: EdgeIdStr = Field(description="Identifier of the drifted edge.")
    edge_type: str = Field(
        description="`sync_target` or `derived_from` (the two provenance-bearing edge types)."
    )
    source_id: DocumentIdStr = Field(description="Edge source document id (the dependent).")
    target_id: DocumentIdStr = Field(
        description="Edge target document id (the canonical/source document)."
    )
    recorded_version_id: DocumentIdStr | None = Field(
        default=None,
        description=(
            "The `synced_from_version` recorded on the edge (a document "
            "id), or null when not recorded."
        ),
    )
    recorded_version_label: str | None = Field(
        default=None,
        description=(
            "The `version_label` of the recorded synced-from document at "
            "the time the drift report was generated, when resolvable."
        ),
    )
    recorded_content_hash: Sha256Str | None = Field(
        default=None,
        description=(
            "The `synced_from_content_hash` recorded on the edge, or null when not recorded."
        ),
    )
    current_head_id: DocumentIdStr | None = Field(
        default=None,
        description=(
            "Document id of the current head of the target's supersedes "
            "chain. Null when `staleness_basis = chain_nonlinear` "
            "(multiple heads — see `competing_head_count`)."
        ),
    )
    current_head_version_label: str | None = Field(
        default=None,
        description="Version label of the current chain head, when resolvable.",
    )
    current_head_content_hash: Sha256Str | None = Field(
        default=None,
        description=(
            "`source_content_hash` of the current chain head. Null on "
            "`chain_nonlinear` and on `recorded_null` rows where we did "
            "not need to compute it."
        ),
    )
    competing_head_count: int | None = Field(
        default=None,
        description=(
            "Number of heads observed when `staleness_basis = "
            "chain_nonlinear`; null otherwise. Operators follow up via "
            "`chain` for full forensics."
        ),
    )
    staleness_basis: StalenessBasis = Field(
        description="Why this edge appears in the drift report."
    )


class DriftReport(BaseModel):
    """Result of a `verify_vault_drift` call.

    Per-vault audit of `sync_target` / `derived_from` edges whose
    recorded provenance has diverged from the current source-chain head.
    `entries` includes one row per edge that is either drifted
    (`content_drift`), informationally noteworthy
    (`chain_advanced_no_content_change`, `recorded_null`), or carrying a
    data-quality issue (`chain_nonlinear`). Edges whose recorded
    provenance still matches the head are absent from the report.
    """

    vault_id: VaultIdStr = Field(description="Identifier of the vault whose edges were walked.")
    total_edges_walked: int = Field(
        description=(
            "Total count of active `sync_target` / `derived_from` edges "
            "the detector inspected. Equals the universe; `len(entries)` "
            "is the subset that triggered a report row."
        )
    )
    summary: dict[str, int] = Field(
        description=(
            "Per-basis counts. Keys are `StalenessBasis` enum values; "
            "each value is the count of `entries` carrying that basis."
        )
    )
    entries: list[DriftEntry] = Field(
        description=(
            "Per-edge report rows; one row per edge whose state warranted operator attention."
        )
    )


class SourceFileIntegrityEntry(BaseModel):
    """Per-document entry in a SourceFileIntegrityReport.

    Surfaced when a document's backing source file is absent under the
    vault storage root (`missing`), when the recorded path is a link
    rather than the retained copy (`symlinked`), when it resolves outside
    the vault's source tree (`out_of_root`), or, when hash verification
    is enabled, present but matching neither the stored digest nor an
    Office fingerprint (`hash_mismatch`). Documents whose source file
    is intact are absent from the report.
    """

    document_id: DocumentIdStr = Field(
        description="Identifier of the document with the integrity issue."
    )
    title: str = Field(description="Human-readable title of the document.")
    source_path: str = Field(description="The document's vault-relative source_path.")
    lifecycle_status: str = Field(
        description="Lifecycle state of the document (active, archived, ...)."
    )
    version_label: str | None = Field(
        default=None,
        description="Version indicator of the document, when set.",
    )
    integrity_status: Literal["missing", "hash_mismatch", "symlinked", "out_of_root"] = Field(
        description=(
            "`missing` — the source file does not exist under the storage "
            "root. `hash_mismatch` — the file exists but its content hash "
            "matches neither the recorded digest nor an Office fingerprint (only emitted "
            "when check_hashes=True). `symlinked` — the recorded path is a "
            "link rather than the retained copy itself. `out_of_root` — the "
            "recorded path resolves outside the vault's source tree. The "
            "last two are emitted in both modes and never read through: "
            "neither names a copy the store will repair in place, so it "
            "refuses to write at such a path, and `out_of_root` outranks "
            "`missing` because that refusal does not depend on whether "
            "anything resolves at the far end."
        )
    )
    expected_content_hash: Sha256Str = Field(
        description=(
            "The digest the audit compared the retained copy against: the "
            "document's stored_content_hash, or its source_content_hash when "
            "that is null. This is what the stored bytes were expected to hash "
            "to, which is not always the document's provenance hash."
        )
    )
    observed_content_hash: Sha256Str | None = Field(
        default=None,
        description=(
            "SHA-256 computed from the on-disk file when check_hashes=True "
            "and the file was readable; null for `missing`, `symlinked` and "
            "`out_of_root` rows and whenever check_hashes=False."
        ),
    )
    path_shared_with: list[DocumentIdStr] = Field(
        default_factory=list,
        description=(
            "Other documents, made from other bytes, whose records name this same "
            "stored file. One file cannot hold the source of both, so a restore of "
            "either is refused while they share it. To separate them, force "
            "re-ingest this document from its original file with document_id set, "
            "audit again, then restore any other document still reported. Where the "
            "file is present, such a pair is found only when check_hashes=True. Empty "
            "when no such document names the file."
        ),
    )


class SourceFileIntegrityRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    check_hashes: bool = Field(
        default=False,
        description=(
            "When true, recompute each present file's SHA-256 and compare "
            "against the digest recorded for the retained copy "
            "(stored_content_hash, or source_content_hash when that is null), "
            "surfacing "
            "`hash_mismatch` rows. Reads each file and rereads eligible Office mismatches "
            "for fingerprinting. Default false performs an existence check only."
        ),
    )
    document_ids: list[DocumentIdStr] | None = Field(
        default=None,
        min_length=1,
        description=(
            "Restrict the audit to these documents, in any lifecycle state. "
            "Documents outside the set are neither read from the store nor "
            "reported. Omitted, the audit covers every document in the vault. "
            "A malformed id rejects the request with invalid_document_id (400); "
            "a well-formed id naming no document rejects it with "
            "document_scope_unmatched (404) rather than narrowing the audit."
        ),
    )

    include_unreferenced: bool = Field(
        default=False,
        description=(
            "List unreferenced files in a vault-wide audit. A scoped audit never lists the "
            "store, even when true. Files from an ingest still in progress may appear."
        ),
    )


class UnreferencedSourceFile(BaseModel):
    """One stored file no document names."""

    path: str = Field(description="Vault-relative file path.")
    size: int = Field(ge=0, description="Size in bytes.")
    modified_at: AwareDatetime = Field(description="Last modification time.")


class SourceFileIntegrityReport(BaseModel):
    """Result of a `verify_vault_source_files` call.

    Per-vault audit that every document's backing source file is present
    under the vault storage root, and — when check_hashes is set — that
    each file matches its retained digest or recorded Office fingerprint.
    `entries` carries one row per document whose source file is missing,
    symlinked, out of root, or mismatched; documents with an intact
    source file are absent.
    """

    vault_id: VaultIdStr = Field(
        description="Identifier of the vault whose source files were audited."
    )
    total_documents_checked: int = Field(
        description=(
            "Total documents inspected across all lifecycle states: every "
            "document in the vault, or the scoped set when `document_ids` was "
            "supplied. `len(entries)` is the subset with a missing or "
            "mismatched file."
        )
    )
    check_hashes: bool = Field(
        description=(
            "Whether on-disk hashes were recomputed and compared (true) or "
            "only existence was checked (false)."
        )
    )
    summary: dict[str, int] = Field(
        description=(
            "Counts keyed by `healthy`, `missing`, `hash_mismatch`, "
            "`symlinked`, and `out_of_root`, over the documents inspected. The "
            "five values sum to total_documents_checked. An additional count, "
            "`rewritten_by_store`, is the subset of healthy files matched by "
            "package fingerprint, zero without hash checks."
        )
    )
    entries: list[SourceFileIntegrityEntry] = Field(
        description=(
            "Per-document rows; one per document whose source file is "
            "missing, symlinked, out of root, or hash-mismatched."
        )
    )

    unreferenced_files: list[UnreferencedSourceFile] | None = Field(
        default=None,
        description=(
            "Files no document names, with vault-relative paths, sizes in bytes and "
            "modification times. Omitted when the store was not listed. Empty after a "
            "complete scan finds none. These files do not count toward document totals."
        ),
    )


class SourceFileRestoreRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source: str | None = Field(
        default=None,
        description=(
            "Absolute path to a file holding the bytes that were originally "
            "ingested. SAGE retains no pristine second copy of a source, so "
            "the caller supplies the bytes to restore. The target document is "
            "resolved from their digest, which is why the bytes must be the "
            "originals rather than a corrected or re-exported version. "
            "Absolute on the machine that holds the file: where the server "
            "cannot reach the caller's filesystem the path is read with the "
            "calling environment's conventions and earns an upload recipe "
            "(`status: upload_required`); where the two share a machine the "
            "server reads it with its own conventions. Unlike an ingest, a "
            "relative path has no vault-relative reading either way. Supply "
            "exactly one of `source` or `transfer_token`."
        ),
    )
    transfer_token: str | None = Field(
        default=None,
        description=(
            "Completion handle from a prior `upload_required` recipe, "
            "redeemed after the recipe's byte leg has delivered the file. "
            "Supply exactly one of `transfer_token` or `source`."
        ),
    )
    document_id: DocumentIdStr | None = Field(
        default=None,
        description=(
            "Optional pin naming the document to restore, for when resolving "
            "the target from the delivered digest is ambiguous (several documents "
            "share a provenance hash) or impossible (a document ingested "
            "before delivered and stored digests were recorded separately, "
            "whose provenance hash describes the stored copy rather than the "
            "delivered bytes)."
        ),
    )
    sha256: Sha256Str | None = Field(
        default=None,
        description=(
            "SHA-256 digest of the file being restored, bare hex or "
            "`sha256:`-prefixed. When supplied, a restore whose delivered bytes "
            "have any other digest is refused (`source_digest_mismatch`) before "
            "the retained copy is touched. On a call that returns an upload "
            "recipe, the token is bound to this digest: the upload endpoint "
            "refuses any other bytes without spending the token, short of "
            "its refusal limit."
        ),
    )


class SourceFileRestoreReport(BaseModel):
    """Result of a `restore_vault_source_file` call.

    Repairs one document's retained source file by writing the delivered
    bytes back at the vault-relative path the document record already
    names. The counterpart to `verify_vault_source_files`, which reports a
    retained copy that changed outside SAGE but cannot repair it: a
    re-ingest would read the difference as a name collision and home the
    document at a second path instead of restoring the first.
    """

    vault_id: VaultIdStr = Field(
        description="Identifier of the vault whose source file was restored."
    )
    document_id: DocumentIdStr = Field(
        description="Identifier of the document whose retained source file was the target."
    )
    source_path: str = Field(
        description=(
            "The document's vault-relative source_path — the path the bytes "
            "were written to. Unchanged by the restore, which never re-homes a "
            "document."
        )
    )
    status: Literal["restored", "already_intact"] = Field(
        description=(
            "Whether bytes were written. `restored` — the retained copy was "
            "missing or mismatched and the delivered bytes were written over "
            "it. `already_intact` — the retained copy already hashed to its "
            "recorded digest and the store was left untouched."
        )
    )
    provenance_verified: bool = Field(
        json_schema_extra={"x-qualifies-success": "status"},
        description=(
            "Whether the delivered bytes were confirmed to be the target "
            "document's. True whenever the target was resolved from their "
            "digest, and whenever a document_id pin was checked against the "
            "record's provenance. False only for a pinned restore of a document "
            "carrying no stored digest: its recorded provenance describes its "
            "stored copy rather than the delivered bytes, so nothing on the "
            "record can confirm the file handed over is the right one."
        ),
    )
    record_refreshed: bool = Field(
        json_schema_extra={"x-qualifies-success": "status"},
        description=(
            "Whether stored_content_hash was updated on the document record. "
            "True only where the store demonstrably rewrote the bytes it was "
            "given, which is the sole reason the recorded digest may move. "
            "False leaves any recorded mismatch reported rather than adopted — "
            "so a restore can report `restored` with this false, which may mean "
            "the bytes were written but the record still describes a different copy."
        ),
    )
    expected_content_hash: Sha256Str = Field(
        description=(
            "The digest the retained copy was required to reproduce before the "
            "restore: the document's stored_content_hash, or its "
            "source_content_hash when that is null."
        )
    )
    observed_content_hash: Sha256Str | None = Field(
        default=None,
        description=(
            "SHA-256 of the retained copy as found before the restore; null "
            "when no copy was present to hash."
        ),
    )
    stored_content_hash: Sha256Str = Field(
        description=(
            "SHA-256 of the retained copy as it stands after the call. Differs "
            "from expected_content_hash under a binding that rewrites its copy "
            "at rest, where writing the same bytes back yields a fresh stored "
            "digest. Whether the document record was updated to match is "
            "reported separately by record_refreshed — this field describes the "
            "store, not the record."
        )
    )


class ReabstractProgressEvent(BaseModel):
    """SSE `progress` event payload for reabstract-deferred.

    Emitted twice per non-PDF document (a `started` event before
    dispatch, then a `completed` or `failed` event after the polling
    loop reaches a terminal pipeline_status) and once per skipped PDF
    or document with no readable text (a `skipped` event). Shape mirrors the ingest pipeline's
    `ProgressEvent` precedent (docs/fs/cas_app_api.openapi.yaml).
    """

    event_type: Literal["progress"] = Field(
        description="Discriminator for the SSE event payload variant; always 'progress'.",
    )
    processed: int = Field(
        description=(
            "Count of documents whose terminal event has already been "
            "emitted in this stream. Zero on the first `started` event; "
            "increments by one on each `completed`, `failed`, or `skipped` "
            "event. Equals `total` once the stream is exhausted."
        )
    )
    total: int = Field(
        description=(
            "Total document count in the reabstract-deferred worklist for "
            "this run, including PDFs that will be skipped when "
            "`include_pdf=False` and documents with no readable text. "
            "Constant across all events in the stream."
        )
    )
    current_document_id: DocumentIdStr = Field(description="Document id this event refers to.")
    current_title: str = Field(
        description=(
            "Human-readable title of the document this event refers to. "
            "Surfaced so the maintenance panel can show the user what is "
            "in flight without a separate get_document round-trip."
        )
    )
    status: Literal["started", "completed", "failed", "skipped"] = Field(
        description=(
            "Per-document status. `started`: dispatch begun, no outcome yet. `completed`: "
            "reabstract reached `abstraction_complete`. `failed`: dispatch raised "
            "(outcome=`dispatch_failed`), a post-dispatch failure was reported "
            "(outcome=`llm_failure`), the wait ceiling elapsed (outcome=`timeout`), or the "
            "document settled at `abstraction_interrupted` (outcome=`interrupted`). `skipped`: "
            "PDF excluded by `include_pdf=False` (outcome=`skipped_pdf`), a document whose "
            "projection holds no readable text (outcome=`no_readable_text`), or the document "
            "settled back at `abstraction_skipped` (outcome=`still_skipped`). Clients switching "
            "on `status` retain the same vocabulary; clients needing the distinction read "
            "`outcome`."
        )
    )
    outcome: ReabstractOutcome | None = Field(
        default=None,
        description=(
            "Per-document terminal classification. Set on `completed`, `failed`, and `skipped` "
            "events; omitted on the leading `started` event. Discriminates within a status: "
            "`failed` carries `dispatch_failed`, `llm_failure`, `timeout` or `interrupted`, and "
            "`skipped` carries `skipped_pdf`, `no_readable_text` or `still_skipped`."
        ),
    )
    error: str | None = Field(
        default=None,
        description=(
            "Failure description. Set on every `failed` event and on a `skipped` event "
            "whose outcome is `still_skipped`, which carries one because a document "
            "that declined abstraction has something to report; omitted on `started`, "
            "on `completed`, and on the `skipped_pdf` and `no_readable_text` forms of `skipped`."
        ),
    )
    elapsed_seconds: float | None = Field(
        default=None,
        description=(
            "Wall-clock seconds from the dispatch attempt until its rejection or the end of the "
            "subsequent wait. Set on `completed`, on `failed`, and on the `still_skipped` form "
            "of `skipped`. A `dispatch_failed` event measures the dispatch attempt only. Omitted "
            "on `started` and on the `skipped_pdf` and `no_readable_text` forms of `skipped`."
        ),
    )


class ReabstractSummaryEvent(BaseModel):
    """SSE `summary` event payload for reabstract-deferred.

    Emitted once at the end of the stream, after all per-document
    progress events. Payload fields (sans the `event_type`
    discriminator) are structurally identical to ReabstractReport so
    the MCP tool aggregator can derive its return dict directly from
    this event.
    """

    event_type: Literal["summary"] = Field(
        description="Discriminator for the SSE event payload variant; always 'summary'.",
    )
    vault_id: VaultIdStr = Field(
        description="Identifier of the vault whose deferred abstracts were processed."
    )
    reabstracted_count: int = Field(
        description=(
            "Number of documents whose pipeline_status transitioned to "
            "abstraction_complete by this run."
        )
    )
    skipped_pdf_count: int = Field(
        description=("Number of source_type=pdf documents excluded because include_pdf was False.")
    )
    no_readable_text_count: int = Field(
        default=0,
        description=(
            "Number of documents not dispatched because their recorded coverage says their "
            "projection holds no readable text. Not failures."
        ),
    )
    failed_count: int = Field(
        description=(
            "Number of documents whose reabstract attempt did not reach abstraction_complete."
        )
    )
    entries: list[ReabstractReportEntry] = Field(
        description=(
            "Per-document outcome records. Length equals reabstracted_count + "
            "skipped_pdf_count + no_readable_text_count + failed_count."
        )
    )


class BatchIngestParsedMetadata(BaseModel):
    """Caller-supplied parsed metadata for one file of a bulk upload.

    Every field is optional. A key outside this set is refused rather than
    ignored.
    """

    model_config = ConfigDict(extra="forbid")

    title: str | None = Field(
        default=None,
        description="Document title. When omitted, the stem of the uploaded file's name seeds it.",
    )
    # Validated per file, so a malformed date is reported for its file rather
    # than refusing the batch; the shape is published all the same.
    date: Annotated[str, PublishedShape(format="date")] | None = Field(
        default=None,
        description=(
            "Document calendar date (YYYY-MM-DD). A value that is not a calendar "
            "date is reported for that file as `invalid_document_date`."
        ),
    )
    project: str | None = Field(default=None, description="Project identifier.")
    codes: list[str] | None = Field(
        default=None,
        description='Code identifiers (e.g. "PV07", "CD-2"), in order.',
    )
    version: str | None = Field(
        default=None,
        description='Canonical version label (e.g. "v1.2.0", "v3.0").',
    )
    doc_type: str | None = Field(default=None, description="Document type.")
    tags: list[str] | None = Field(
        default=None,
        description=(
            "Tags for the document, in order, each carried whole: a tag that "
            "contains a comma stays one tag. `codes` sets the same field, so an "
            "entry supplying both is refused at "
            "`files.<n>.parsed_metadata.tags` before any file is ingested."
        ),
    )


class BatchIngestFileMetadata(BaseModel):
    """Per-file source type and optional parsed metadata for a bulk upload.

    Aligned by position with the multipart file parts: the Nth entry in
    ``BatchIngestUploadMetadata.files`` describes the Nth uploaded file.
    """

    model_config = ConfigDict(extra="forbid")

    source_type: str | None = Field(
        default=None,
        description=(
            "Source artifact format for this file: markdown (.md, .markdown), "
            "docx (.docx, .dotx), xlsx (.xlsx), pptx (.pptx, .potx), pdf (.pdf), "
            "structured_data (.json, .jsonl, .yaml, .yml, .toml, .xml, .csv, .tsv), "
            "image (.png, .jpg, .jpeg, .gif, .webp, .heic, .heif, .tif, .tiff), "
            "audio (.mp3, .m4a, .wav, .flac, .ogg, .oga, .opus) "
            "or video (.mp4, .m4v, .mov, .webm, .mkv). "
            "Optional: when omitted, it is inferred from the file's extension; "
            "an extension no format lists is reported for that file as "
            "`source_type_unresolved`."
        ),
    )
    sha256: Sha256Str | None = Field(
        default=None,
        description=(
            "Optional SHA-256 of this file, as 64 hex characters in either case, bare or "
            "`sha256:`-prefixed. Checked before retention, including dry runs. A mismatch "
            "is a per-file `source_digest_mismatch`; a malformed string refuses the "
            "request with 400 `invalid_sha256` at `files.<index>.sha256`. Omission or "
            "null leaves the digest undeclared."
        ),
    )
    parsed_metadata: BatchIngestParsedMetadata | None = Field(
        default=None,
        description=(
            "Optional caller-supplied parsed metadata for this file (keys: "
            "title, date, project, codes, version, doc_type, tags). When "
            "omitted, the file stem seeds the title and the vault's configured "
            "filename parser fills the remaining fields."
        ),
    )
    tier3_metadata: dict | None = Field(
        default=None,
        description=(
            "Optional Tier-3 metadata for this file, validated against the "
            "`metadata_schema` the vault config declares for the file's "
            "resolved doc_type. A payload the schema rejects, or "
            "any payload for a doc_type declaring no schema, is reported for "
            "that file as `tier3_schema_violation` and leaves the rest of the "
            "batch to run. A sibling of `parsed_metadata`, not a key in it: "
            "`parsed_metadata` carries the Tier-1 fields a filename parser can "
            "supply, and Tier-3 metadata never comes from a filename."
        ),
    )


class BatchIngestUploadMetadata(BaseModel):
    """JSON metadata envelope accompanying multipart batch-ingest uploads.

    Sent as the ``metadata`` form field alongside the ``files`` parts of a
    multipart/form-data batch-ingest request.
    """

    model_config = ConfigDict(extra="forbid")

    infer_edges: bool = Field(
        default=True,
        description=(
            "Runs the order-sensitive batch comparisons (version_chain and "
            "filename_code_match) when true. Configured identifier-mention rules always run "
            "during indexing on every batch or single ingest. No request can opt out. Read "
            "mention edges or candidates after the response. The batch summary excludes them."
        ),
    )
    needs_review: bool = Field(
        default=True,
        description=(
            "When true (default), every document in the batch lands with "
            "metadata_confirmed=false in the metadata-review queue. "
            "When false, caller-supplied metadata is committed "
            "as authoritative."
        ),
    )
    agent: AgentNameStr | None = Field(
        default=None,
        description=AGENT_ARGUMENT_DESCRIPTION
        + " Applies to every document and production edge the batch writes.",
    )
    dry_run: bool = Field(
        default=False,
        description=(
            "When true, evaluate every uploaded file and report one preview "
            "or one refusal per entry without persisting anything. No source "
            "is retained, no projection, indexing or abstraction runs, no "
            "record is written, and edge inference does not run whatever "
            "`infer_edges` says. The uploaded bytes are staged only for the "
            "evaluation and are discarded with the rest of the staging "
            "directory when the stream ends, so a real run afterwards "
            "uploads them again. Files are evaluated against committed state "
            "as it stood at batch start, so a sequential dependency within "
            "one batch is not reflected: two entries carrying identical "
            "bytes each report no duplicate."
        ),
    )
    files: list[BatchIngestFileMetadata] = Field(
        description=(
            "Per-file descriptors aligned by position with the uploaded file "
            "parts. Length must equal the number of uploaded files."
        ),
    )


class DocumentsCreated(BaseModel):
    """Nested counter for ``SummaryEvent.documents_created``."""

    new: int = Field(
        description="Documents this batch created and did not link as the successor of another.",
    )
    new_version: int = Field(
        description="Documents this batch created and linked as the successor of another.",
    )


class ProgressEvent(BaseModel):
    """SSE ``progress`` event payload.

    Emitted on file start, completion, and error during the per-file
    ingestion phase.
    """

    event_type: Literal["progress"] = Field(
        description="Discriminator for the SSE event payload variant; always 'progress'.",
    )
    file_index: BatchFileIndex = Field(description="Zero-based index of this file in the batch.")
    total_files: int = Field(description="Total file count in the batch.")
    filename: str = Field(description="Filename this progress event refers to.")
    stage: Literal["projection"] = Field(
        description="Pipeline stage the event applies to.",
    )
    status: Literal["started", "completed", "failed"] = Field(
        description="Per-file processing status the event reports.",
    )
    document_id: DocumentIdStr | None = Field(
        default=None,
        description='Set when status="completed". Document ID assigned by SAGE.',
    )
    error: str | None = Field(
        default=None,
        description='Set when status="failed". Caller-facing error message.',
    )


class EdgeWarning(BaseModel):
    """A single warning from post-ingest edge resolution.

    An edge that was dropped, an edge whose lifecycle side effects did
    not fully apply, a chain repair that was withheld, or a document no
    version-chain edge was inferred for.
    """

    source: str = Field(
        description=(
            "Source document id of the affected edge."
            " When reason is `version_order_undetermined`, the document no edge "
            "was inferred for."
            " Empty when a rule is skipped before it identifies a pair."
        ),
    )
    target: str = Field(
        description=(
            "Target document id of the affected edge."
            " Empty when a rule is skipped before it identifies a pair."
        ),
    )
    edge_type: str = Field(
        description="Edge type of the affected edge (e.g. supersedes).",
    )
    reason: str = Field(
        description=(
            "Machine-readable warning reason. One of `ingestion_failed` "
            "(the source or target file failed to ingest; a batch ingest no longer "
            "reports it, because edges are planned after the files are stored); "
            "`supersede_target_read_failed` (the supersession target could "
            "not be read before the edge write); `supersede_target_missing` "
            "(the supersession target does not exist); "
            "`reserved_transition` (supersede would land in `relocated`); "
            "`supersede_target_not_transitionable` (the target's lifecycle "
            "state forbids supersession or version links conflict with the plan); "
            "`chain_repair_withheld` (an edge removal was skipped because a "
            "related supersession was refused); `edge_removal_failed` (a "
            "planned edge removal raised); `edge_creation_failed` (the edge "
            "write raised); `lifecycle_transition_failed` (the edge was "
            "created but the target's lifecycle write failed); "
            "`chunk_lifecycle_sync_failed` (the target's lifecycle write "
            "succeeded but the chunk-store lifecycle sync failed); "
            "`self_referential_edge` (both endpoints resolved to one document, "
            "so nothing was written or staged); `duplicate_batch_entry` (one "
            "file was listed more than once in the batch and edge inference "
            "read its first entry only; `source`, `target` and `edge_type` are "
            "empty and `detail` names the file as the caller did); "
            "`version_order_undetermined` (the version labels and existing edges do "
            "not settle where the document named by `source` belongs in its "
            "version chain, or it has no version label and was stored after its "
            "chain already held a version, so no supersedes edge was inferred for "
            "it; `target` is empty). The "
            "vocabulary is extensible; consumers should tolerate unknown "
            "reasons."
        ),
    )
    detail: str = Field(
        description="Human-readable explanation of the warning.",
    )


class BatchIngestFileError(BaseModel):
    """One per-file failure recorded during a batch ingest.

    Every entry carries the message-only shape; a failure that was a typed
    SAGE error additionally carries its ``code`` and ``detail``, so a caller
    can branch on the code and read the same payload the single-document
    ingest surface returns for that error. ``file_index`` is the one field
    that separates two entries whose ``filename`` and ``source_path`` both
    coincide, as they do for two same-named uploads.
    """

    file_index: BatchFileIndex = Field(
        description=(
            "Zero-based position of the file in the batch, the same index the "
            "`progress` events report. Distinguishes two failures whose "
            "`filename` and `source_path` coincide, as two same-named uploads "
            "do."
        ),
    )
    filename: str = Field(
        description="Basename of the file as staged for ingestion.",
    )
    source_path: str = Field(
        description=(
            "The file as the caller named it: the path or filename the caller "
            "supplied, never a server-side resolved or staging location. "
            "Distinguishes two failures whose staged basenames coincide."
        ),
    )
    message: str = Field(
        description=(
            "Human-readable error text. For a typed SAGE error this is the "
            "error's own message; otherwise the rendered exception."
        ),
    )
    code: str | None = Field(
        default=None,
        description=(
            "Machine-readable error code, present only when the failure was a "
            "typed SAGE error. The same code the single-document ingest "
            "surface returns for that error. A batch builds each file's "
            "request from its source, source type, declared digest and metadata, "
            "so the codes that can appear are the single-document codes that "
            "depend on none of a predecessor, a force re-ingest, a chain-head "
            "token or a relocation pointer: `adapter_config_invalid`, "
            "`adapter_not_found`, `duplicate_content`, `invalid_doc_type`, "
            "`invalid_document_date`, `invalid_parameter`, "
            "`reserved_transition`, `source_digest_mismatch`, `source_file_not_found`, "
            "`source_path_shared`, "
            "`source_type_unresolved`, `source_unreadable`, `tier3_schema_violation`, "
            "`tier3_unique_constraint_inactive`, `tier3_unique_constraint_violation`, "
            "`vault_migration_in_flight`, `vault_source_path_refused`, "
            "`vault_source_store_refused` and `vault_source_store_unavailable`. "
            "`source_digest_mismatch` reports a declared digest that does not match "
            "the delivered bytes, before retention, including on dry runs, or a "
            "file that changed while it was being ingested. "
            "A later attempt at the same file may succeed past "
            "`vault_migration_in_flight`, `vault_source_store_unavailable`, "
            "`source_path_shared` and a file that changed."
        ),
    )
    detail: dict[str, Any] | None = Field(
        default=None,
        description=(
            "Structured error payload, present only when the failure was a "
            "typed SAGE error that carries one. Shape is per error code; for "
            "`vault_source_path_refused` it carries `source_path`, the refused "
            "file as the caller named it."
        ),
    )


class BatchPipelineFailure(BaseModel):
    """One file a batch stored as a document whose processing then failed."""

    file_index: BatchFileIndex = Field(
        description="Zero-based position of the file in the batch, as in `progress` events.",
    )
    filename: str = Field(description="Basename of the file as staged for ingestion.")
    document_id: DocumentIdStr = Field(description="The document the file was stored as.")
    pipeline_error: str | None = Field(
        default=None,
        description="The document's `pipeline_error`: why its processing failed.",
    )


class SummaryEvent(BaseModel):
    """SSE ``summary`` event payload.

    Emitted once at the end of the batch, after all per-file events.
    Carries the summary returned to non-streaming callers (MCP tool).
    """

    event_type: Literal["summary"] = Field(
        description="Discriminator for the SSE event payload variant; always 'summary'.",
    )
    documents_created: DocumentsCreated = Field(
        description=(
            "Document-creation counts for this batch, split by whether the "
            "document opens a chain or extends one."
        ),
    )
    metadata_pending: int = Field(
        description=(
            "Count of documents in this batch whose extracted metadata is not yet confirmed."
        ),
    )
    edges_created: dict[str, int] = Field(
        description="Tier 1 edges created in production, keyed by edge type.",
    )
    edges_staged: dict[str, int] = Field(
        description="Tier 2 edges inserted into staging_edges, keyed by edge type.",
    )
    edges_removed: int = Field(
        description="Pre-existing edges removed during this batch (e.g. supersession cleanup).",
    )
    edges_dropped: int = Field(
        description=(
            "Planned edges dropped rather than created or staged. Causes: "
            "both endpoints resolved to one document (`self_referential_edge`); a Tier-1 "
            "supersession was refused (`supersede_target_read_failed`, "
            "`supersede_target_missing`, `reserved_transition`, or "
            "`supersede_target_not_transitionable`); a chain-repair "
            "replacement add was withheld after a sibling refusal (no "
            "warning entry records this drop); or the edge write failed "
            "(`edge_creation_failed`). Drops and edge_warnings entries are "
            "not 1:1 -- some warnings report failures that drop no edge."
        ),
    )
    abstracts_generated: int = Field(
        description=(
            "Number of documents for which a semantic abstract was generated during this batch."
        ),
    )
    abstracts_deferred: int = Field(
        description=(
            "Documents for which abstraction was skipped (empty projection "
            "or abstraction disabled in vault config)."
        ),
    )
    error_count: int = Field(
        description="Total number of per-file errors recorded during the batch.",
    )
    errors: list[BatchIngestFileError] = Field(
        description=(
            "Per-file error records for files that failed to ingest in this "
            "batch, one entry per failure; each names the file's position in "
            "the batch, the staged filename, the file as the caller named it, "
            "and the error message, and a typed SAGE error additionally "
            "carries its code and detail."
        ),
    )
    pipeline_failures: list[BatchPipelineFailure] = Field(
        default_factory=list,
        description=(
            "Files that were ingested and whose processing then failed: the "
            "document is stored with `pipeline_status` `failed`. They are not in "
            "`errors` and not to be sent again; `recompute_pipeline` processes "
            "the document again."
        ),
    )
    edge_warnings: list[EdgeWarning] | None = Field(
        default=None,
        description=(
            "Warnings from batch edge planning and resolution. Each names the edge type, a "
            "machine-readable reason, and a human-readable detail. Source and target are empty "
            "when a rule is skipped before it identifies a pair. Present only when warnings "
            "were produced."
        ),
    )
    dry_run: bool = Field(
        default=False,
        description=(
            "Echo of the request flag. When true nothing was persisted, "
            "every creation and edge count above is zero by construction, "
            "and `previews` carries what the batch would have done."
        ),
    )
    previews: list[IngestPreview] | None = Field(
        default=None,
        description=(
            "One preview per file the batch evaluated successfully under "
            "`dry_run`, in batch order. Files that would have been refused "
            "appear in `errors` instead, so the two lists together account "
            "for the batch. Present only on a dry run."
        ),
    )


class EvalRetrievalResult(BaseModel):
    vault_id: VaultIdStr = Field(
        description="Identifier of the vault whose assertions were evaluated."
    )
    passed: bool = Field(description="True if all assertions passed.")
    assertion_count: int = Field(description="Total number of assertions evaluated.")
    failure_count: int = Field(description="Number of assertions that did not pass.")
    failures: list[AssertionFailure] = Field(description="Per-assertion failure details.")


# ---------------------------------------------------------------------------
# Vault listing and statistics (BE-001 through BE-006)
# ---------------------------------------------------------------------------


class VaultDocTypeEntry(BaseModel):
    value: str = Field(description='Doc type identifier (e.g. "design_spec").')
    label: str = Field(description="Human-readable label for UI display.")


class VaultLifecycleState(BaseModel):
    value: str = Field(description='Lifecycle state identifier (e.g. "active", "archived").')
    label: str = Field(description="Human-readable label for UI display.")
    is_terminal: bool = Field(
        default=False,
        description="Terminal states cannot be transitioned out of.",
    )


class VaultAdapterInfo(BaseModel):
    source_type: str = Field(description="Source artifact format the adapter handles.")
    extensions: list[str] = Field(
        description='File extensions handled by this adapter (e.g. [".md", ".markdown"]).'
    )


class VaultSummary(BaseModel):
    id: VaultIdStr = Field(description="Unique vault identifier.")
    name: str = Field(description="Human-readable vault name.")
    description: str | None = Field(
        default=None,
        description="Vault-config description text; null when no description was authored.",
    )
    document_count: int = Field(
        description=(
            "Number of documents in the vault across every lifecycle state, "
            "including archived predecessors; the vault-stats read gives the "
            "per-state breakdown."
        )
    )
    doc_types: list[VaultDocTypeEntry] = Field(
        default_factory=list,
        description="Doc-type vocabulary configured for this vault.",
    )
    lifecycle_states: list[VaultLifecycleState] = Field(
        default_factory=list,
        description="Lifecycle states configured for this vault, in display order.",
    )
    adapters: list[VaultAdapterInfo] = Field(
        default_factory=list,
        description=(
            "Source adapters this SAGE process can project, with the file "
            "extensions each handles. Process-wide capability, identical "
            "for every vault (CAS-ADR-046)."
        ),
    )
    projects: list[str] = Field(
        default_factory=list,
        description=(
            "Distinct project identifiers observed across the vault's "
            "documents. Derived from the project metadata field at response "
            "time."
        ),
    )


class UnavailableVault(BaseModel):
    """A vault that exists but is not being served."""

    id: VaultIdStr = Field(description="Vault id.")
    reason: VaultUnavailableReason = Field(
        description=(
            "Why the vault is unavailable. `configuration_missing`: no stored "
            "configuration. `configuration_invalid`: the stored configuration "
            "fails validation. `storage_outdated`: the vault's storage schema "
            "lacks required tables or keys. `load_failed`: any other failure to load at "
            "startup. `storage_absent`: the vault's storage is gone. "
            "`storage_error`: its storage failed while the listing was read. "
            "The server log carries the failure itself."
        )
    )


class VaultListResponse(BaseModel):
    """The vaults known to the running server."""

    vaults: list[VaultSummary] = Field(description="Every vault being served.")
    count: int = Field(ge=0, description="Number of vaults in `vaults`.")
    unavailable_vaults: list[UnavailableVault] = Field(
        default_factory=list,
        description=(
            "Vaults that exist but are not being served, by id. Always present, "
            "and empty when there are none. Such a vault needs repair, not a "
            "replacement."
        ),
    )
    inventory_complete: bool = Field(
        default=True,
        description=(
            "False when the server could not read its vault inventory at "
            "startup, so vaults may exist that neither list names. Always "
            "present, and stays false until the server restarts."
        ),
    )
    read_meta: ReadMeta = Field(
        default_factory=ReadMeta.bodiless,
        description=(
            "Self-describing read markers (CAS-ADR-039), carrying the build "
            "that answered. No vault-configuration fingerprint: the answer "
            "spans every vault rather than being computed under one "
            "vault's configuration (CAS-ADR-055)."
        ),
    )


class HealthIndicators(BaseModel):
    pending_metadata_count: int = Field(
        description=(
            "Documents whose extracted metadata is unconfirmed, excluding "
            "those in a terminal lifecycle state."
        )
    )
    pending_edge_count: int = Field(
        description=(
            "Tier 2 staging edges awaiting review. Not lifecycle-filtered, "
            "unlike the doc-scoped counters beside it: a staging edge is not "
            "doc-scoped and carries no lifecycle state of its own."
        )
    )
    deferred_abstract_count: int | None = Field(
        description=(
            "Documents with pipeline_status=abstraction_skipped, excluding "
            "those in a terminal lifecycle state. Null when abstraction is "
            "disabled in the vault config."
        )
    )
    failed_ingestion_count: int = Field(
        description=(
            "Documents with pipeline_status=failed, excluding those in a terminal lifecycle state."
        )
    )
    interrupted_abstract_count: int = Field(
        description=(
            "Documents with pipeline_status=abstraction_interrupted, excluding "
            "those in a terminal lifecycle state: abstraction work a stopped "
            "worker dropped rather than attempted, or an edit superseded and "
            "the server is about to resume. Counted apart from "
            "failed_ingestion_count because no stage failed and nothing is "
            "wrong with the document; dropped work re-runs at the next server "
            "start, and the bulk reabstract sweep reaches it before then."
        )
    )


class LastOptimizeSummary(BaseModel):
    at: datetime = Field(description="UTC timestamp of the most recent content-store optimize.")
    bytes_reclaimed: int = Field(description="Bytes reclaimed by the most recent optimize.")
    versions_cleaned: int = Field(
        description="Dataset versions pruned by the most recent optimize."
    )
    fragments_merged: int = Field(description="Fragments merged by the most recent optimize.")


class EdgeDefinition(BaseModel):
    edge_type: str = Field(description="Edge type name, unique within the response.")
    description: str = Field(
        pattern=r"\S",
        description="What the relationship means, read from source to target. Never blank.",
    )
    origin: Literal["standard", "auxiliary", "reserved"] = Field(
        description=(
            "standard (the same in every vault), auxiliary (defined by this vault) or reserved "
            "(a held name that cannot be written). For display: do not reject a response over "
            "a value you do not know."
        )
    )
    resolution_policy: ResolutionPolicy = Field(
        description="Resolution policy of the type; TBD for a reserved name."
    )
    writable: bool = Field(
        description="Whether a new edge or staged candidate of this type is accepted."
    )


class EdgeVocabulary(BaseModel):
    read_meta: ReadMeta = Field(
        default_factory=ReadMeta.bodiless, description=_STAMPED_READ_META_DESCRIPTION
    )
    entries: list[EdgeDefinition] = Field(
        description=(
            "Every edge type the vault defines: standard, then auxiliary, then reserved, "
            "each group ordered by edge_type."
        )
    )


class VaultStatsResponse(BaseModel):
    total_documents: int = Field(description="Total number of documents in the vault.")
    by_lifecycle_status: dict[str, int] = Field(description="Document count per lifecycle status.")
    by_doc_type: dict[str, int] = Field(description="Document count per doc_type.")
    by_source_type: dict[str, int] = Field(description="Document count per source_type.")
    total_edges: int = Field(description="Total number of production edges in the vault graph.")
    by_edge_type: dict[str, int] = Field(description="Edge count per edge_type.")
    staging_edge_count: int = Field(
        description="Number of edges in the Tier 2 staging table awaiting review."
    )
    graph_store_size_bytes: int = Field(
        description=(
            "Live on-disk byte footprint of the graph store (CAS-ADR-042) -- "
            "the summed relation size of the "
            "documents/edges/staging_edges/document_tags tables."
        )
    )
    content_store_size_bytes: int = Field(description="On-disk size of the content store in bytes.")
    content_store_row_count: int = Field(
        description=(
            "Total content-store row count across all documents, summed over every "
            "surface the store holds."
        ),
    )
    content_store_version_count: int = Field(
        description=(
            "Count of retained content-store dataset versions, summed over every surface "
            "the store holds; rises with un-optimized write churn."
        ),
    )
    content_store_small_fragment_count: int = Field(
        description=(
            "Count of small (un-compacted) content-store fragments, summed over every "
            "surface the store holds; rises with un-optimized write churn and is merged "
            "away by optimize."
        ),
    )
    last_ingestion_at: datetime | None = Field(
        description="Timestamp of the most recent successful ingestion, if any."
    )
    health: HealthIndicators = Field(description="Vault-level health indicators.")
    last_optimize: LastOptimizeSummary | None = Field(
        default=None,
        description=(
            "Summary of the most recent content-store optimize, or null if the "
            "vault has never been optimized."
        ),
    )
    migration_started_at: datetime | None = Field(
        default=None,
        description=(
            "When the migration currently running on this vault began, or null when "
            "none is. A running migration outlives a caller that stops waiting for "
            "it, so poll this rather than calling migrate_vault again. Held in the "
            "serving process, so it reports a migration this process is running."
        ),
    )


# ---------------------------------------------------------------------------
# Hash check (BE-007 through BE-009)
# ---------------------------------------------------------------------------


class HashCheckRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    hashes: list[Sha256Str] = Field(description="SHA-256 hex digests to check for existence.")


class HashCheckMatch(BaseModel):
    exists: bool = Field(
        description="True when a document with this hash already exists in the vault."
    )
    document_id: DocumentIdStr | None = Field(
        default=None,
        description=(
            "Document id when exists=true; null otherwise. Where several "
            "documents carry the hash, the one named is a version a "
            "supersession has not retired, then one delivered as these "
            "bytes over one keeping them as its retained copy, lowest "
            "document id among equals."
        ),
    )


class HashCheckResponse(BaseModel):
    """Result of a bulk hash existence check."""

    matches: dict[Sha256Str, HashCheckMatch] = Field(
        description=(
            "One entry per distinct canonical hash (`sha256:<64 lowercase "
            "hex>`) in the request, carrying `exists` and, when matched, "
            "`document_id`. Empty only when the request's `hashes` was empty."
        )
    )
    read_meta: ReadMeta = Field(
        default_factory=ReadMeta.bodiless,
        description=_STAMPED_READ_META_DESCRIPTION,
    )


# ---------------------------------------------------------------------------
# Vault config endpoints (PUT /sage_vaults/{vault_id}/config, POST /sage_vaults)
# ---------------------------------------------------------------------------


class UpdateVaultConfigRequest(BaseModel):
    """Section-level config update.

    Each provided top-level section replaces the current section
    wholesale; omitted sections are preserved unchanged. Section
    structure follows docs/fs/sage/vault_config.schema.json.
    """

    model_config = ConfigDict(extra="forbid")

    vault: dict | None = Field(
        default=None,
        description=(
            "Replacement for the vault section of the vault configuration; "
            "structure per vault_config.schema.json. Omit to leave "
            "unchanged."
        ),
    )
    document_types: dict | None = Field(
        default=None,
        description=(
            "Replacement for the document_types section; structure per "
            "document_types.schema.json. Omit to leave unchanged."
        ),
    )
    lifecycle: dict | None = Field(
        default=None,
        description=(
            "Replacement for the lifecycle section; structure per "
            "lifecycle.schema.json. Omit to leave unchanged."
        ),
    )
    metadata_extraction: dict | None = Field(
        default=None,
        description=(
            "Replacement for the metadata_extraction section; structure "
            "per metadata_extraction.schema.json. Omit to leave "
            "unchanged."
        ),
    )
    adapter_defaults: dict | None = Field(
        default=None,
        description=(
            "Replacement for the adapter_defaults section; structure per "
            "vault_config.schema.json. Omit to leave unchanged."
        ),
    )
    edge_inference: dict | None = Field(
        default=None,
        description=(
            "Replacement for the edge_inference section; structure per "
            "edge_inference.schema.json. Omit to leave unchanged."
        ),
    )
    abstraction: dict | None = Field(
        default=None,
        description=(
            "Replacement for the abstraction section of the vault configuration. "
            "Omit to leave unchanged."
        ),
    )
    retrieval_health: dict | None = Field(
        default=None,
        description=(
            "Replacement for the retrieval_health section of "
            "the vault configuration. Omit to leave unchanged."
        ),
    )
    timing: dict | None = Field(
        default=None,
        description="Replacement for the timing section. Omit to leave unchanged.",
    )
    edge_type_registry: dict = Field(
        default=MISSING,
        strict=True,
        description=(
            "Replace the complete auxiliary edge type set in entries and pass the config_version "
            "from get_vault_config as expected_config_version when editing that set."
        ),
    )
    expected_config_version: str = Field(
        default=MISSING,
        strict=True,
        pattern=r"^[1-9][0-9]*$",
        description=(
            "Version returned by get_vault_config, as a positive decimal string. "
            "Omit to skip the caller's version check."
        ),
    )
    dry_run: bool = Field(
        default=False,
        description=(
            "Validate and preview the merged config without storing it or reloading services. "
            "The response carries `status='previewed'`, `dry_run=true`, `warnings` and "
            "`preview.changed_sections`. Force has no effect on a preview. Warnings report "
            "destructive changes, stale versions and blocked auxiliary changes."
        ),
    )


class CreateVaultRequest(BaseModel):
    """Full config dict for new vault creation."""

    model_config = ConfigDict(extra="forbid")

    config: dict = Field(
        description=(
            "Full vault configuration object. Structure defined by "
            "``docs/fs/sage/vault_config.schema.json``. Before anything is "
            "written it is validated as a vault configuration, and each "
            "``adapter_defaults`` entry is checked by the adapter that reads "
            "it; a configuration that fails either is refused with "
            "``vault_config_validation_error``. Optional edge_type_registry.entries "
            "declares the vault's auxiliary edge types."
        )
    )


class VaultConfigPreview(BaseModel):
    """Structural diff of a would-be vault config update.

    Populated only on dry-run responses; lists which top-level sections
    of the vault config would change if the request were committed.
    """

    changed_sections: list[str] = Field(
        description=(
            "Names of the top-level config sections (e.g., "
            "`document_types`, `lifecycle`, `adapter_defaults`) whose "
            "merged value differs from the currently-persisted value. "
            "Empty list when the request is a no-op (every supplied "
            "section is byte-identical to the current state)."
        )
    )


class UpdateVaultConfigResponse(BaseModel):
    """Returned after a vault config update (real-run or dry-run preview)."""

    status: Literal["updated", "previewed"] = Field(
        description=(
            "`updated` on a successful real-run write. `previewed` on a "
            "dry-run preview; no configuration or registry state was "
            "modified."
        )
    )
    config_version: str | None = Field(
        default=None,
        description="Committed configuration version, or the stored version for a preview.",
    )
    vault_id: VaultIdStr = Field(
        description="Id of the vault whose config was (or would be) updated."
    )
    warnings: list[str] = Field(
        description=(
            "Configuration update warnings, including a stale version on a preview "
            "or a committed update awaiting reload. Destructive-change warnings are "
            "populated when `force=true` "
            "was used on a real-run to override the 409 rejection, OR "
            "when `dry_run=true` returned a preview that would trip "
            "destructive-change detection (dry-run always "
            "surfaces warnings in the response body rather than raising)."
        )
    )
    dry_run: bool = Field(
        default=False,
        description=(
            "True when the request set `dry_run=true`; in that "
            "case no configuration or registry state was modified and `preview` "
            "carries the would-be projection of the config sections that "
            "would change. Note: vault-config updates are a config "
            "mutation, not a document field mutation, so the change "
            "surface is the existing `preview` field rather than a "
            "separate `changes` block."
        ),
    )
    preview: VaultConfigPreview | None = Field(
        default=None,
        description=(
            "Structural diff populated on dry-run; null on a "
            "real-run. This is the would-be projection of the config "
            "sections that would change."
        ),
    )
    tier3_uniqueness_activations: list[Tier3UniquenessActivation] = Field(
        default_factory=list,
        description=(
            "On a real run, every `unique_keys` declaration in the new "
            "configuration whose index is in place, built by this write or "
            "already present. Empty on a dry run."
        ),
    )
    tier3_uniqueness_collisions: list[Tier3UniquenessCollision] = Field(
        default_factory=list,
        description=(
            "On a real run, the collisions keeping a `unique_keys` declaration "
            "made before this write from being enforced; writes that "
            "declaration governs are refused with "
            "`tier3_unique_constraint_inactive` until they are resolved and "
            "`migrate_vault` runs. A declaration this write adds never "
            "appears here: one that collides refuses the write with "
            "`tier3_unique_activation_blocked`. Empty on a dry run."
        ),
    )


# ---------------------------------------------------------------------------
# Staging edges (BE-010 through BE-013)
# ---------------------------------------------------------------------------


class StagingEdge(BaseModel):
    id: EdgeIdStr = Field(description="Unique identifier for this staging edge.")
    source_id: DocumentIdStr = Field(description="Origin document id for the proposed edge.")
    target_id: DocumentIdStr = Field(description="Target document id for the proposed edge.")
    edge_type: str = Field(description="Proposed edge type.")
    inference_evidence: str = Field(
        description=(
            "Free-text rationale produced by the inference strategy that "
            "proposed this edge (e.g. \"filename code 'PV07' matches covered "
            'document").'
        )
    )
    confidence_tier: int = Field(
        default=2,
        description="Inference tier (Tier 2 = staged for review).",
    )
    created_at: datetime = Field(description="Timestamp when this staging edge was created.")


class StagingEdgeListResponse(BaseModel):
    """The suggested edges awaiting review."""

    items: list[StagingEdge] = Field(description="Staging edges awaiting review.")
    count: int = Field(ge=0, description="Number of staging edges in `items`.")
    read_meta: ReadMeta = Field(
        default_factory=ReadMeta.bodiless,
        description=_STAMPED_READ_META_DESCRIPTION,
    )


class StagingEdgeConfirmRequest(BaseModel):
    """Optional body of a staging-edge confirm; a confirm may send none."""

    model_config = ConfigDict(extra="forbid")

    agent: AgentNameStr | None = Field(
        default=None,
        description=AGENT_ARGUMENT_DESCRIPTION + " Recorded on the production edge.",
    )


class StagingEdgeUpdateRequest(BaseModel):
    """Body of a staging-edge update: the action that resolves the edge."""

    model_config = ConfigDict(extra="forbid")

    action: str = Field(
        description=(
            'One of "confirm", "dismiss". "confirm" promotes the staging edge to a production '
            'edge; "dismiss" deletes it without creating one. Any other value is refused with '
            "invalid_action."
        ),
    )
    agent: AgentNameStr | None = Field(
        default=None,
        description=AGENT_ARGUMENT_DESCRIPTION
        + " Recorded on the production edge a confirm creates; a dismiss records nothing.",
    )


class StagingEdgeConfirmResponse(BaseModel):
    """Returned after promoting a staging edge to a production edge."""

    confirmed: Literal[True] = Field(
        description="Discriminator confirming the staging edge was promoted; always true."
    )
    staging_edge_id: EdgeIdStr = Field(
        description="Id of the staging edge that was promoted (now deleted)."
    )
    production_edge_id: EdgeIdStr = Field(
        description=(
            "Id of the production edge: the one created, or "
            "the existing edge the confirmation matched."
        )
    )


class StagingEdgeDismissResponse(BaseModel):
    """Returned after dismissing a staging edge."""

    dismissed: Literal[True] = Field(
        description="Discriminator confirming the staging edge was dismissed; always true."
    )
    staging_edge_id: EdgeIdStr = Field(
        description="Id of the staging edge that was dismissed (now deleted)."
    )


# ---------------------------------------------------------------------------
# Pending metadata (BE-014 through BE-015)
# ---------------------------------------------------------------------------


class ExtractedField(BaseModel):
    value: str | None = Field(
        default=None, description="The extracted value, or null if unavailable."
    )
    source: str = Field(description="How this field was derived.")
    alt_value: str | None = Field(default=None, description="Optional alternative candidate value.")
    alt_source: str | None = Field(default=None, description="Source label for alt_value.")


class PendingMetadataItem(BaseModel):
    document: Document = Field(description="The document awaiting metadata confirmation.")
    extracted_fields: dict[str, ExtractedField] = Field(
        description=(
            'Per-field annotation. Keys include "title", "doc_type", '
            '"project", "tags", "document_date" depending on which '
            "fields were extracted."
        )
    )


class PendingMetadataPage(BaseModel):
    """One page of the pending-metadata queue, ordered by document id."""

    items: list[PendingMetadataItem | DocumentSummaryLight] = Field(
        description=(
            "The documents on this page. Under `response_mode=full` each is a "
            "`PendingMetadataItem`; under `light` each is a "
            "`DocumentSummaryLight`, the row catalog search returns."
        )
    )
    total_available: int = Field(
        description="Number of documents in the whole queue, before paging."
    )
    limit: int = Field(description="The page size this page was read with.")
    offset: int = Field(description="The number of queue documents skipped before this page.")
    response_mode: ResponseMode = Field(
        description=(
            "The row shape this page carries. Echoes an explicit request; when "
            "the request named none, `light` if the page holds more than five "
            "rows and `full` otherwise."
        )
    )
    warnings: list[str] | None = Field(
        default=None,
        description=(
            "Caller-facing warnings about this page, such as a deprecated field "
            "its rows carry; null when there are none."
        ),
    )
    read_meta: ReadMeta = Field(
        default_factory=ReadMeta.bodiless,
        description=_STAMPED_READ_META_DESCRIPTION,
    )


# ---------------------------------------------------------------------------
# Error response
# ---------------------------------------------------------------------------


_ERROR_MODELS = _build_error_models(ReadMeta)
globals().update(_ERROR_MODELS)
_ERROR_ENVELOPE_ADAPTER = TypeAdapter(
    Union[tuple(model for name, model in _ERROR_MODELS.items() if name.endswith("Error"))]
)


class ErrorResponse(BaseModel):
    """Uniform error envelope for all endpoints."""

    @classmethod
    def __get_pydantic_json_schema__(cls, core_schema: Any, handler: Any) -> dict:
        schema = handler(_ERROR_ENVELOPE_ADAPTER.core_schema)
        schema["oneOf"] = schema.pop("anyOf")
        mapping = {}
        for branch in schema["oneOf"]:
            resolved = handler.resolve_ref_schema(branch)
            code = resolved.get("properties", {}).get("code", {}).get("const")
            if code is not None:
                mapping[code] = branch["$ref"]
        schema["discriminator"] = {"propertyName": "code", "mapping": mapping}
        return schema

    @model_validator(mode="before")
    @classmethod
    def _typed_detail(cls, value: Any) -> Any:
        if isinstance(value, dict):
            value = dict(value)
            value["detail"] = _select_error_detail(
                value.get("code", ""), value.get("detail"), _ERROR_MODELS
            )
        return value

    code: str = Field(
        description=(
            "Machine-readable error code (e.g., "
            '"invalid_lifecycle_transition", "document_not_found").'
        )
    )
    message: str = Field(description="Human-readable error description.")
    detail: dict | SerializeAsAny[BaseModel] | None = Field(
        default=None,
        description=(
            "Additional context. Structure varies by error type (e.g., "
            "current_state and attempted_action for lifecycle transition "
            "errors)."
        ),
    )
    read_meta: ReadMeta = Field(
        default_factory=lambda: ReadMeta(success=False, body_present=False),
        description=(
            "Self-describing read markers (CAS-ADR-039). `success=False` on the "
            "error envelope, parallel to the success-response marker."
        ),
    )


# ---------------------------------------------------------------------------
# Transfer (caller-local byte channel)
# ---------------------------------------------------------------------------


class UploadRecipeItem(BaseModel):
    """One byte-delivery leg of an upload recipe: which caller-local file to
    send, where, and with what one-time token."""

    source: str = Field(
        description=(
            "The caller-local source path this leg delivers, echoed verbatim "
            "from the originating call."
        )
    )
    transfer_id: str = Field(
        description=(
            "Public identifier of the pending transfer; carried in error "
            "envelopes and the delivery receipt so legs can be correlated."
        )
    )
    token: str = Field(
        description=(
            "One-time upload token for this leg, presented in the token "
            "header. Valid for exactly one successful delivery. A refused "
            "delivery leaves it retryable until the deployment's refusal "
            "limit is reached; the refusal that reaches it reclaims the "
            "transfer."
        )
    )
    url: str = Field(description="Complete URL of the byte-delivery leg, used verbatim.")
    sha256: Sha256Str | None = Field(
        default=None,
        description=(
            "The digest this leg's token is bound to, echoed in canonical form "
            "from the originating call's `sha256`. The upload endpoint admits "
            "only bytes with this digest. Absent when the call declared none, "
            "in which case the token admits any bytes."
        ),
    )
    dry_run_validated: list[DryRunValidator] | None = Field(
        default=None,
        description=(
            "On a dry run, the validators that read no source bytes and that "
            "this leg's file gave something to check, each of which passed "
            "before the recipe was returned. The checks that need the bytes -- "
            "the content hash, the duplicate verdict, the declared digest -- "
            "run when the call is repeated with the transfer token, as does "
            "the `tier3_metadata` check of a force re-ingest that names no "
            "doc_type and neither pins the record it reuses nor declares its "
            "`sha256`. `force_pin` names the check of a force re-ingest's "
            "`document_id` pin against the declared `sha256`, made only when "
            "the call carries both; without the digest the pin waits for the "
            "bytes. Absent outside a dry run, and on a leg carrying "
            "`dry_run_error`."
        ),
    )
    dry_run_error: BatchIngestFileError | None = Field(
        default=None,
        description=(
            "On a batch dry run, the refusal this leg's file would get from a "
            "validator that reads no bytes, in the shape the batch summary "
            "reports a failed file. `file_index` is the entry's position in "
            "the call's `files`. Absent when the file passed, outside a dry "
            "run, and on the single-document ingest, which refuses the call "
            "instead."
        ),
    )


class UploadRecipe(BaseModel):
    """Returned in place of an ingest result when the call named a
    caller-local source the server cannot read. Carries everything the
    caller's environment needs to deliver the bytes to the upload endpoint,
    after which the originating call is repeated with the transfer token to
    complete the ingest. Every URL and token is used verbatim; nothing is
    composed caller-side."""

    status: Literal["upload_required"] = Field(
        default="upload_required",
        description=(
            "Recipe discriminator. Always `upload_required`: the call cannot "
            "read the caller-local source, so the caller's environment must "
            "deliver the bytes to the upload endpoint before repeating the "
            "call with the transfer token."
        ),
    )
    method: Literal["PUT"] = Field(
        default="PUT",
        description="HTTP method of the byte-delivery leg. Always `PUT`.",
    )
    token_header: Literal["X-Upload-Token"] = Field(
        default="X-Upload-Token",
        description=(
            "Name of the request header that carries the upload token on the "
            "byte-delivery leg. Always `X-Upload-Token`."
        ),
    )
    expires_at: datetime = Field(
        description=(
            "When the minted tokens lapse. On a multi-leg recipe this is the "
            "earliest leg's expiry, so no leg lapses before it. The whole "
            "exchange (every leg's byte delivery plus the completion call) "
            "must finish before this instant; after it, re-issue the "
            "originating call to mint fresh tokens."
        )
    )
    max_bytes: int = Field(
        description=(
            "Ceiling on a single delivered body in bytes; a larger upload is aborted mid-stream."
        )
    )
    uploads: list[UploadRecipeItem] = Field(
        description=(
            "One byte-delivery leg per caller-local source file. Deliver each "
            "file with its own token to its own URL; a single-file call "
            "carries exactly one entry."
        )
    )


class DownloadRecipe(BaseModel):
    """Returned in place of a written file when the call named a
    caller-local target the server cannot write. Carries everything the
    caller's environment needs to fetch the bytes from the download endpoint
    and verify them locally against the promised size and digest. Every URL
    and token is used verbatim; nothing is composed caller-side."""

    warnings: list[str] | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description=_RESPONSE_WARNINGS_DESCRIPTION,
    )
    processing_coverage: ProcessingCoverage = Field(
        default_factory=ProcessingCoverage,
        description=(
            "System-owned achieved processing coverage; "
            "unknown evidence does not imply completeness."
        ),
    )
    status: Literal["download_required"] = Field(
        default="download_required",
        description=(
            "Recipe discriminator. Always `download_required`: the call "
            "cannot write to the caller-local target, so the caller's "
            "environment must fetch the bytes from the download endpoint."
        ),
    )
    method: Literal["GET"] = Field(
        default="GET",
        description="HTTP method of the byte-fetch leg. Always `GET`.",
    )
    url: str = Field(description="Complete URL of the byte-fetch leg, used verbatim.")
    token: str = Field(
        description=(
            "One-time download token, presented in the token header. "
            "Consumed at redemption; a failed fetch is retried by re-issuing "
            "the originating call."
        )
    )
    token_header: Literal["X-Download-Token"] = Field(
        default="X-Download-Token",
        description=(
            "Name of the request header that carries the download token on "
            "the byte-fetch leg. Always `X-Download-Token`."
        ),
    )
    transfer_id: str = Field(description="Public identifier of the pending transfer.")
    expires_at: datetime = Field(
        description=(
            "When the token lapses; after it, re-issue the originating call to mint a fresh one."
        )
    )
    content_hash: Sha256Str = Field(
        description=(
            "SHA-256 of the bytes the fetch will deliver, in canonical "
            "`sha256:<hex>` form; verify the fetched file against it."
        )
    )
    content_size: int = Field(description="Exact byte count the fetch will deliver.")
    filename: str = Field(
        description=(
            "Basename of the delivered content, suitable as a local filename "
            "when the requested target is a directory."
        )
    )
    write_to_path: str = Field(
        description=(
            "The caller-local target path echoed verbatim from the "
            "originating call; the fetched bytes belong there."
        )
    )


class TransferUploadResult(BaseModel):
    """Receipt for a completed byte delivery: what the server staged, so the
    sender can verify the delivery against the local file before issuing the
    completion call."""

    transfer_id: str = Field(
        description=("Public identifier of the pending transfer the bytes were staged against.")
    )
    size: int = Field(description="Byte count received and staged.")
    sha256: str = Field(
        description=(
            "SHA-256 hex digest of the staged bytes, bare hex to compare "
            "directly against a local checksum of the source file."
        )
    )

# Processing coverage and publication

The coverage components in `docs/fs/sage/sage_core_api.openapi.yaml` define SAGE-owned
Tier 1 evidence under CAS-ADR-059. The six dimensions are independent. A terminal
pipeline status describes execution and does not establish any coverage dimension.
Historical records return unknown scope; provisioning never infers completeness or
schedules corpus processing.

A pending dimension has admitted work without established evidence. Unknown means
no trustworthy evidence is available. Not applicable means the dimension does not
apply. Limited scope describes established observations without claiming an exhaustive
source. Complete requires the applied processing identity, exact known counts where
counts are supplied, and no unknown remainder. Units remain independent; the contract
has no overall percentage. Source retention records durable storage, while the existing
source and stored hashes identify provenance and the expected retained bytes. Retention
does not assert a fresh integrity audit.

The Word, PowerPoint and PDF adapters say so when they meet authored text they do not
project, and the projection dimension is then limited with an unknown remainder. A Word document names the kinds
it holds: `equations_not_extracted`, `charts_not_extracted`, `diagrams_not_extracted`,
`embedded_objects_not_extracted`, `imported_documents_not_extracted`,
`form_values_not_extracted`, `headers_and_footers_not_extracted`,
`comments_not_extracted`, `symbols_not_extracted` for a symbol whose character is not
known, and `other_text_not_extracted` for text no other name
covers, or for a footnotes or endnotes part that does not parse. A PowerPoint deck
shares `equations_not_extracted`, `diagrams_not_extracted`,
`embedded_objects_not_extracted` and `comments_not_extracted`, and adds
`chart_data_not_extracted`, for a chart whose title alone is read, and `max_slides`,
for slides past the configured limit. A PDF has `form_values_not_extracted`,
`annotations_not_extracted`, `max_pages`, for pages past the configured limit, and an
entry that names by number the pages that hold content and gave no text, as in
`pages_without_text: 2, 5-7`; a list that would not fit ends with how many more there
are. `text_recognition_failed` beside it says that recognizing those pages failed, so
another attempt may still read them, once the recognition tools are installed; a bulk
recompute selects such a document whatever its reader version. What an adapter leaves out by rule, listed in its module, is not reported.

`begin_processing_attempt` increments a durable document fence without changing served
artifacts or their dimension generations. `publish_processing` checks that fence under
a database row lock, replaces an affected artifact group and its evidence in one
transaction, and leaves other dimensions intact. A stale attempt changes nothing.
Passage replacement publishes projection, keyword and embedding evidence together;
abstraction publication commits its document surface, generated text and evidence
reference together. Different groups may settle independently. A replacement that
fails before publication leaves the earlier served generation available. Existing
producers without trustworthy scope facts publish explicitly unknown evidence.

Pipeline observations use the same attempt fence and the existing `pipeline_status`
authority. They do not create a schedule or a second queue. Recovery derives work from
that status, retains established coverage, and allocates replacement identity rather
than converting a stale in-progress marker into completed evidence.

Passage/coverage reads use one repeatable database snapshot. Scored retrieval carries
the snapshot's coverage with its excerpts, including across hybrid fusion. Light rows, including automatic reductions,
carry `coverage_summary`. It reports the attempt and whether all dimensions are
complete or not applicable. It lists limited, pending and unknown dimensions in
processing order, omitting empty lists, and names the abstraction quality mode
when known. Full summaries and
`get_document` keep the full object. Source and
projection download recipes carry the originating coverage. Raw byte streams keep
their existing byte-only contract; callers obtain evidence through document reads.

The summary is bounded to 65536 UTF-8 bytes. Each dimension permits 8 distinct count
units, 16 limitation strings of at most 512 characters, and 64 location ranges. A
manifest permits 32 location ranges, occupies at most 16384 canonical JSON bytes,
and carries a source hash, generation and content hash matching its summary. Its
SHA-256 covers compact sorted-key JSON containing `entries` and `unknown_remainder`.
Effective configuration has at most 32 keys and 4096 serialized bytes. These limits
bound the record itself; aggregate counts and unknown remainder avoid an exhaustive
omission ledger. The whole-object bound is measured on the stored form.

A served coverage object carries each distinct effective configuration once, in a
`configurations` block keyed by its canonical configuration hash, and each dimension
and `abstraction_quality` with a configured identity names its entry in a sibling
`configuration_ref`. Both are derived from the identities on every read, recomputed
rather than trusted when supplied, and never stored, so stored coverage keeps its
shape and the hashes keyed on a whole identity (embedding accounting and the
abstraction allowance ledger) do not move. Only the stored identity keeps
its own `configuration`. For example, look up a projection's configuration
as `coverage.configurations[coverage.projection.configuration_ref]` when
the projection has an identity.

Normal startup provisioning adds a nullable coverage column to every attached vault
idempotently; null is legacy unknown evidence. No manual operator migration is added. No data backfill or live reprocessing is required. Reopening a
restored legacy store follows the same provisioning path. Purge removes coverage
with its document; manifests are embedded bounded detail rather than separate orphans.
The projection and passage identities of a document stored one passage per paragraph
carry `split_paragraphs: true` in their configuration, whatever its size. Without the
key, the document was stored one passage per section. That record, not the document
type's current setting, says how the stored passages were made.

Maintenance passage replacement invalidates affected evidence transactionally unless
it publishes fresh evidence through the shared seam. If the invalidated attempt is
still active, the same transaction records `abstraction_interrupted` and its cause.
The superseded worker publishes nothing under the old attempt. If the source is
unchanged and nothing newer owns the document, it admits the document again and
continues from the stored checkpoint, keeping its claim; otherwise it releases the
claim, and startup recovery takes up whatever is still interrupted.

Metadata changes preserve source and selected passage scope. A change to the
title or tags records `document_title_not_embedded` on `passage_embeddings`.
The edit waits for an embedding and clears the gap after publishing the vector.
A failure between the two writes can leave the gap reported until recomputation.
An active ingest or full recompute handles the title on resume. An abstract-only
run does not. A migration can also supersede a waiting edit. Recordings and
older documents without recorded settings, mismatched allowances or tokenizers,
oversized inputs and spent budgets can all leave the gap in place.
Rewriting derived
keyword text invalidates published keyword evidence; rewriting a document surface
invalidates its published abstraction evidence. Unsupported producer facts stay unknown.

A metadata mutation captures its document after derived-text maintenance
under the document lock. After embedding, only coverage comes from a second
read under the lock. Each bulk item retains its own values and version token.
A preview keeps current evidence because it does not rewrite served artifacts.

Recovery selects pending documents solely from existing `pipeline_status`.
An internal nullable next-stage checkpoint on that same row preserves admitted
work: `indexing` for a new projection/replacement, `abstraction` for an explicit
stored-passage request. Admission records status, checkpoint and attempt fence
atomically with its document writes. Initial content publication retains the indexing
checkpoint. Final indexing publication advances it to abstraction in the same
transaction as settled embedding evidence and `indexed_at`.
Failure or a stale fence changes none of that publication group. Interrupted work
retains its checkpoint; a fresh service recovers the requested stage without
reconstructing intent from volatile jobs or timestamps. Retry after published
Stage2 reuses those passages instead of repeating correct indexing.

An explicit reabstract request remains Stage3-only over persisted bounded authored
source evidence. Missing legacy evidence is recovered through bounded retained-source
inspection with verified source identity; unavailable sources or unsupported legacy
formats remain explicit failures. Stored passages remain readable, but their presence
alone cannot establish source provenance. Missing passages are refused at admission;
if they disappear later, source reprojection first records the indexing checkpoint
under the current fence. Newer owners cannot be overwritten by stale observations.

Provisioning adds the nullable internal checkpoint idempotently and leaves old
rows null. It is neither caller-writable metadata nor returned document data,
and cannot schedule a terminal document. Null historical checkpoints use existing
stage facts only for compatibility: a known newer projection requires indexing;
legacy passage-only work remains recoverable. No historical completeness, stage
or coverage is backfilled. The queue remains volatile under CAS-ADR-041.

Admission keeps its own publication fence through source retention, inline execution, and queued retries. Initial insertion establishes that fence with status and stage; later reads never adopt another worker's attempt.

# Authorized vault configuration changes

Document-write permission does not authorize schema or configuration changes.
Read the exact target vault's current configuration and the served update contract
before proposing or making a change. Observed facets cannot replace declared rules.

Section updates replace that whole section. Preserve every existing key that is
meant to remain; `document_types` is also a whole section, not a one-type patch.
Build the replacement from a fresh read, make the intended edit and inspect a dry
run where supported. Readback includes defaults: resending that exact section can
report no change, while omitting default-filled keys can report a change even when
it looks equivalent. `changed_sections` reports the submitted replacement, not
proof of a semantic change or a successful write.

After an authorized write reread the section and compare intended values and
preserved keys; where relevant use a supported dry-run lifecycle action to inspect
valid actions. Reconcile failures before retry. Do not add `force` just to make a
refusal pass; destructive warnings can require a new scope decision.

For a schema migration, inventory stored values before narrowing. Reads can accept
a declared filter key without validating historical values against the proposed
write schema; a readable row is not proof its next write will validate. Stage the
migration as widen, authorized row backfill, verify all affected rows, then narrow.
A dry-run write with a retired value can expose `tier3_schema_violation`. Handle
concurrent writers and interrupted phases explicitly; do not claim migration
complete while incompatible values remain.

`source_types` on a document type constrains filename-based type resolution. An
explicit, schema-valid `doc_type` can bypass that filename inference constraint;
a new source format alone is not a reason to edit vault configuration. Confirm the
served adapter/source-type support separately.

## Splitting paragraphs for search

A heading section is normally one passage with one embedding. Where a section
covers several subjects, as diary entries and running notes do, that one vector
stands for all of them and a semantic search for any one subject ranks poorly.
Set `"split_paragraphs": true` on such a document type, and each paragraph becomes
a passage of its own. Leave it off for documents whose sections each keep to one
subject: it gains them nothing and still costs the vectors.

What counts as a paragraph depends on the format:

- **Markdown and other text:** a blank line ends one.
- **Word and PowerPoint:** each paragraph counts, list items included, and a table is
  one. A slide without a title takes a short first text box as its heading, and that box
  stays one passage.
- **Images:** each paragraph that text recognition finds counts.
- **Data files:** each row of a CSV or TSV file becomes a passage, and so does each
  record or top-level group of a JSON, JSON Lines, YAML or TOML file. XML is split the
  same way only where its elements stand on lines of their own. A value that contains a
  blank line is cut there.
- **PDF:** the text SAGE reads has line ends but no paragraph marks. It is cut where a
  page ends, even in mid-sentence, and little else is split, so the setting does not
  help these files. Scanned PDFs are the same.
- **Excel:** passages are not affected.

What it costs and changes:

- One vector per paragraph, several times as many as before in ordinary prose. The
  heading path is embedded with each, so a long document reaches its embedding
  allowance sooner. Paragraphs left without a vector are reported in
  `processing_coverage` as `selection_budget`, and stay readable and findable by
  keyword.
- A quoted phrase or an exclusion in a keyword query is met within one passage, so
  it no longer spans paragraphs.
- A search result shows the matching paragraph. Use `read_section` for its context.
- `read_projection`, `read_section` and `list_headings` return the same text either
  way.

The setting has no per-document override. The type a document ends up with at
ingest decides, `misc` included. Changing the setting, or a document's type, leaves
stored passages as they are, and so does `migrate_vault`. To apply it to a document
already stored, call `recompute_pipeline` with a `reprocessing_decision`; that also
regenerates the abstract. Try it on a few documents and compare searches before
recomputing a whole type.

## Declaring dates

In a `metadata_schema`, declare a calendar day as `"type": "string", "format":
"date"` and a moment as `"format": "date-time"`; add `"null"` to the type to let
the value be absent. These two formats are enforced on every write, and they
are what makes a field sort chronologically and accept range filters. Any other
`format` is an annotation. Declare one field name in the same format across
document types: where they differ, a sort or range is refused until the request
names a `doc_type`. Before declaring a format on a field that already holds
values, check those values: a nonconforming one stays readable, but any later
change to its document's typed metadata is refused until that value is corrected.

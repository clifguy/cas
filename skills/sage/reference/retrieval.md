# Retrieval, identity and graph evidence

Read the selected deployment's current descriptions for modes, filter shapes,
pagination and response fields. Use catalog enumeration for every matching record;
semantic search discovers relevance and cannot establish completeness. Use keyword
search for exact text, then read projections or exact stored heading paths.

## Researching with search and traversal

Use this procedure for substantive topical research, thorough collection of
evidence, reconstruction of a person's views, comparison, intellectual history,
or synthesis. Direct document and quotation lookups can use search and a source
read alone. Use catalog enumeration for exhaustive lists and the chain operation
for version history.

1. **Discover the vocabulary and find primary sources.** Use `list_edge_types`
   on the target vault to learn the declared types, meanings and resolution
   policies. Use semantic, keyword and catalog retrieval as appropriate to
   establish primary sources independently for each topic. Read the principal
   sources and resolve the versions relevant to the question. Distinguish
   historical evidence from the author's current position.
2. **Walk one hop in both directions from each principal source.** Check the
   inbound and outbound results for edge type, direction, rationale and version
   context. If relevant revisions could have different neighborhoods, compare
   them using the specific versions. Apply the served traversal contract for
   effective edges, masking and truncation. See
   [effective edges versus stored anchors](#effective-edges-versus-stored-anchors)
   when literal anchors or masked relationships matter. Report material gaps if
   traversal is unavailable or results remain incomplete.
3. **Compare neighborhoods and follow promising paths.** Look for shared sources
   and connections between principal sources. Follow evidence of development,
   revision, influence, application, exemplification, documentary support or
   tension when it could change the account. Use the selected vault's vocabulary
   and stop expanding once further hops add no material evidence.
4. **Read connected documents and match passages to links.** For a source
   shared by several topics, make a short evidence list before moving on.
   Give each link its own entry with the topic, the supporting passage and
   what it adds or changes. Look through the whole source for each topic.
   If the first passage explains only one link, search within the document
   for the other topic's terms, titles and distinctive phrases. Flag any
   link the text does not substantiate.
5. **Reconcile the evidence for each topic.** Trace a recurring phrase or
   idea back to its earliest documented source. Distinguish who originated
   it, who conveyed it and who later shaped its interpretation or use.
   Credit only the roles the evidence supports. Keep firsthand testimony
   distinct from your interpretation and leave unresolved conflicts open.
6. **Use the evidence list when writing.** Include each material finding
   from a shared source where it bears on that topic, with its attribution.
   Check the finished answer against each entry for lost qualifications,
   contradictions or changes of mind. Explain which connections the
   records establish and what supports any new synthesis you propose.

## Enumerating and identifying current documents

Request light records for large sweeps, paginate through the declared total/cursor,
and fetch details only where needed. A light response can omit tags: missing fields
are not empty values. When the served tag filter combines values with AND, OR needs
one query per tag followed by a document-ID union. For large sweeps an available
authenticated REST client can execute one bounded scripted pagination pass; use its
live OpenAPI schema, configured endpoint and existing authentication. REST access is
not implied by MCP access. Avoid reconstructing full documents from search chunks.

A typed field declared `format: date` or `date-time` sorts chronologically and
takes a range such as `{"gte": "2026-01-01", "lt": "2026-02-01"}`, each bound in
the field's own format, so a date-time bound needs a timezone. An exact date-time
filter matches every spelling of the same instant, while facets count each stored
spelling separately, and list operators compare each element's text. A stored
value that breaks its declared format matches no range and sorts with the
documents lacking one; an exact filter on its text still finds it.

A repeated tier-3 identifier can identify several revisions. Resolve every candidate
through the complete configured version chain, accounting for all pages and its
linearity. Divergent titles do not split a chain. Distinct disconnected chains under
one supposedly unique identifier are a collision to report, not an invitation to
pick the newest timestamp or repair identity. A fork, truncated chain or failed
lookup leaves currentness unresolved. Verify the chosen head's lifecycle as well.

## Effective edges versus stored anchors

Traversal applies chain resolution, anchors, retractions and merge tombstones. A
query from a predecessor can return a dependent whose literal edge never touches
that predecessor. Returned nodes do not establish literal edge ownership; outbound
deduplication can also mask sibling edges. Read the served traversal semantics and
compare edge counts when multiplicity matters.

To inspect actual anchors, enumerate production edge rows with an exact source or
target document filter. Use the chain operation for version history. An inherited
edge anchored on a valid predecessor is correct; **do not recreate or re-anchor it
merely because a successor exists**. Missing successor-owned rows do not mean lost
references. Verify validity and any retraction before proposing a scoped change.
Staged candidates and production edges are separate evidence.

## Projection versus retained source

A projection is the readable text surface, not an editing baseline or the original
binary file. Retrieve retained source bytes to edit and supersede. Use the served
source-delivery contract; inspect body form, size and hash, and execute any returned
recipe with [transfer guidance](transfer.md).

The projection is derived text, lossy by design. What survives depends on the source
format: binary formats can lose text, link targets, styles, images, comments and
layout, while other formats keep more. Something absent from a projection is not
absent from the document. Read the retained source before you audit a document's
formatting, links or images, report that it is missing content, or report an
extraction defect. A binary document's projection without formatting or link targets
is working as designed. Source text missing from a projection is at most a suspected
extraction defect. Report the document ID, its `source_content_hash`, the SHA-256 of
the projection text as served, the adapter version from
`processing_coverage.projection.identity.adapter` (or the record's `adapter_version`
where projection coverage is unknown), the missing text, and whether the served
description documents that kind of loss for the format. Anything else you note
alongside such a report, such as a missing footer or header, either carries the
same fields as its own suspected-defect report or is left out of the report.

REST inline content can refuse binary formats with `binary_content_refused`; use
that deployment's raw content route (currently `/documents/{id}/content` under its
vault route) or its supported download recipe. Do not decode a projection as DOCX,
PDF, PPTX or XLSX. Verify actual binary bytes against `stored_content_hash`, or against
`source_content_hash` where the stored hash is null; success on Markdown establishes
nothing about binary retrieval. `source_content_hash` identifies the bytes delivered at
ingest and `stored_content_hash` the retained copy. SharePoint may later rewrite Office
metadata. If the download differs from the as-stored digest, use
`verify_vault_source_files` with hashes enabled for that document. A healthy
file counted in `rewritten_by_store` matched the package fingerprint. This
does not establish byte identity. MCP and REST delivery shapes may differ.
Discover the route from the served contract. Never invent a REST path or assume
text delivery works for binary retrieval.

Facet counts establish observed vocabulary, not schema or uniqueness. Free-form tags
can exceed result limits: narrow the query and label the vocabulary slice. Under
concurrent writers vault totals move; they cannot prove your operation changed
nothing else. Record and reread exactly the touched document identities, lifecycle,
metadata and lineage. A supersession can explain total +1/archived +1, but that
signature alone is not proof of correct identity or absence of unrelated changes.

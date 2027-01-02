# Change records

Every change to the published contract carries a **change record**: one YAML
file under `records/` stating whether the change is a patch or requires a new
minor release (CAS-ADR-008). A record carries no version number and stays where
it lands. The release that publishes it is the first whose tag contains it.
Concurrent changes therefore add independent files instead of contending for the
next number, which is what made them conflict at merge under the counters this
replaces.

## When a record is required

A change needs a record when it touches any of:

- a file listed in `../manifest.json`;
- either OpenAPI specification (`../sage/sage_core_api.openapi.yaml`,
  `../cas_app_api.openapi.yaml`);
- `../manifest.json` itself (an artifact delisted, an entry reworded);
- the MCP tool catalog, `../sage/sage_mcp_tools.catalog.json`. The catalog is
  generated from the servers, and a test gate fails when it is stale, so a change
  to an MCP tool's signature or docstring reaches this rule through the catalog:
  regenerate it with `python -m scripts.dump_mcp_catalog --write`.

A description-only change needs a `patch` record. There is no separate escape
hatch.

## Format

The file name is a short kebab-case slug describing the change, ending in
`.yaml` (`scored-response-excerpts.yaml`). It is not parsed, but it orders the
release notes, which take the records in file-name order. Records are never
removed, so the name must be new; make it specific.

The fields are defined by `change_record.schema.json`:

```yaml
classification: minor            # patch | minor
category: [capability]           # minor only: capability, caller-adaptation, operator-adaptation
summary: >-                      # for maintainers: what changed, which artifacts
  Scored search responses over the inline budget are excerpted...
for_callers: >-                  # minor: release-note text; empty for a pure patch
  An oversize semantic or keyword response now arrives inline with long passages cut.
```

A minor may also name the declared major release that carries it, in
`major_release`; see [Declared major release](#declared-major-release).

A record is published text: the substrate's public-posture scan reads it, so it
names no tickets, pull requests, or people.

*CAS Release Classification* (a steering document in the CAS vault) enumerates
which changes fall in each category and what stays a patch. When unsure,
classify minor; the owner can downgrade.

## The contract comparison

`python -m scripts.substrate_changes check` runs the gate locally. It compares
the working tree with its merge base on the branch the change was cut from,
`origin/main` or `origin/v4`, whichever is nearer; pass `--base` and `--head`
for a commit range. Pass `--base origin/main` to check `v4` itself for `main`,
or when the branch holds new commits of both. CI runs it on every pull request.

The check compares both OpenAPI specifications and the MCP catalog. If it finds
an added operation, tool, parameter, accepted value, or response field, or a
removal, rename, new requirement, or narrowed schema, a `patch` record fails. An
added response status is classified by what it answers: a success (2xx) is a
capability, and any other status is a refusal a caller must now handle, so a
caller adaptation. The same holds for an error code a tool's published error
schema gains or loses, and for an arm added to a union only non-2xx responses
reach. When
the owner judges such a finding a patch anyway, for example because it declares
behaviour the server already had, the record carries the owner's override:

```yaml
classification: patch
summary: Declare the three error codes the batch ingest already returned.
detector_override:
  reason: The server already returned these codes; the contract now lists them.
```

The override covers the change's findings as a whole, not one finding, so its
reason should account for all of them; the gate warns when a record carries an
override the comparison finds nothing for. The override is for the owner to
write, not the author. The comparison sees
shape, not meaning: a changed default behind an unchanged schema, and every
operator-facing change, still depend on the author's classification.

## Deprecation before adaptation

CAS-ADR-008 clause 8 has a caller adaptation that withdraws or changes something
callers use follow a deprecation of it. The gate holds a removal (a rename is a
removal beside an addition), a narrowed input, and a changed default to that rule.
It applies to adaptations released after 3.0, and reads deprecations only from
releases after 3.0.

**Deprecating.** Mark the element on the contract in the same change:
`deprecated: true` on the OpenAPI operation, parameter, response header, or
schema, or an MCP tool or parameter description that opens with `Deprecated:`.
On MCP, JSON Schema's own `deprecated: true` in a parameter's input schema also
counts; with the description prefix it is still one deprecation. The record names what it
deprecates, the replacement, and the earliest date the adaptation may ship:

```yaml
classification: minor
category: [caller-adaptation]
summary: Deprecates the limit parameter of the things listing.
for_callers: >-
  limit is deprecated; use page_size. It may be removed from 2027-01-15.
deprecates:
  - surface: sage_core_api          # sage_core_api | cas_app_api | mcp
    pointer: paths//things/get/parameters/query:limit
    replacement: page_size
    earliest_adaptation: "2027-01-15"   # quoted, so YAML keeps it a string
```

The pointer is the one the contract comparison prints in its findings. The gate
fails a change that marks a deprecation no record declares, and a record that
declares one the contract does not mark. The exception is a deprecated value,
value format or default: its parameter's description states it, so no mark is
looked for. For a value format or default, the nearest description at or above
the element the pointer names (the parameter's own, or an enclosing one) must
say it is deprecated, since the gate later reads the withdrawal there. It must
go on saying so in every change until a release publishes the deprecation. A deprecated default's pointer ends in `/default`; a deprecated
value's is `.../enum/<value>`, the pointer its removal is reported at, so the
deprecation covers that value and no other. A deprecated value format, a class
of values such as timestamps, ends in `.../format/<name>`. A `/` in the value is written `~1` and a `~`
is written `~0`, as in a JSON Pointer. For an operation listed in
`WARNING_CARRIERS` in `sage/services/deprecations.py`, declare the form there
too, so a caller using it is warned in the response; another operation first
needs a warnings field and its service wired to that module.

A deprecated response field is marked `deprecated: true` on the schema property,
and its record's pointer is that property
(`components/schemas/<Component>/properties/<field>`). Its registry entry names
the field as `Component.field`, and is accepted only for an operation whose
service reports that component to `response_field_warnings`
(`RESPONSE_FIELD_COMPONENTS` in the same module). The warning follows the
response, not the request: a response warns exactly when it carries that
component, including a shape the server chose itself.

**Adapting.** The adaptation ships in a later release than the deprecation, and
no sooner than 30 days after the day that release was tagged, or the recorded `earliest_adaptation` if later. Its record names the
deprecation it follows. A deprecated element covers the elements inside it, so a
deprecated operation covers the removal of its parameters:

```yaml
classification: minor
category: [caller-adaptation]
summary: Removes the limit parameter deprecated in release 3.1.
for_callers: limit is gone; use page_size.
follows_deprecation:
  - release: "3.1"
    surface: sage_core_api
    pointer: paths//things/get/parameters/query:limit
```

The project owner may set aside a later announced date by writing a
`notice_waiver` with a reason on the affected entry. The later release and
30-day minimum still apply, and every other entry keeps its own date.

```yaml
follows_deprecation:
  - release: "3.1"
    surface: sage_core_api
    pointer: paths//things/get/parameters/query:limit
    notice_waiver:
      reason: All known callers have moved to page_size.
```

A withdrawn value format or default yields no comparison finding, since its
deprecation lives in prose, so the gate reads the withdrawal from that prose
instead. Take the nearest description at or above the element the pointer
names that mentions deprecation on the base. If on the head neither it nor any
description between it and the element does, the change withdraws the form,
and an added record must name that deprecation in `follows_deprecation` or
claim an exemption. This holds whatever the record's classification, and each deprecation the change withdraws needs its own
entry, naming the release that published it. A deprecation is spent once a
released record has followed it, by that release and by its pointer or an
enclosing one on the same surface; naming a spent deprecation is refused.
Composition branches are matched by content, as the comparison matches them,
so reordering them withdraws nothing. Removing the element outright is a
removal, held as above. A withdrawal whose new wording still mentions
deprecation is not detected; name it anyway.

**Exempt.** An adaptation ships without a deprecation, or before its window
closes, only for a `security-exposure`, a `data-integrity` fault, an element
`never-served` to a caller, or a change a `declared-major-release` carries under
its waiver. The record names the exemption and the reason, and
its `summary` and `for_callers` say so too. The exemption covers the change's
withdrawing findings as a whole:

```yaml
exemption:
  kind: never-served
  reason: The operation was specified but no server implemented it.
```

## Declared major release

`major_releases.yaml` lists the major releases the project owner has declared:
the version, what it replaces, whether deprecation is waived for it, and where
that was announced. `major_releases.schema.json` defines its fields. The owner
writes it, and a declaration comes before any change it carries reaches `main`.
The gate reads the list from the revision it checks, so it cannot tell which came
first; the owner sees to that.

A change that such a release carries names it, and claims the waiver where it
withdraws or changes something callers use:

```yaml
classification: minor
category: [caller-adaptation]
summary: >-
  Removes the limit parameter of the things listing. Release 4.0 carries this
  without a deprecation, under its declared waiver.
for_callers: >-
  limit is gone; use page_size. It was not deprecated first: release 4.0 waives
  deprecation.
major_release: 4.0.0
exemption:
  kind: declared-major-release
  reason: The owner declared 4.0.0 with deprecation waived, and announced it.
```

As with any exemption, `summary` and `for_callers` say so too. An exemption covers
the whole change, so put the claim on the record that names the release.

The record makes no minor release due, and `release` refuses a commit containing
it unless `--major` is given. Every later change that crosses a minor boundary
names the major release too: one that does not makes a minor release due that can
no longer be made.

The gate refuses an unreleased record that:

- claims `declared-major-release` and names no `major_release`;
- names a release the list does not declare;
- claims `declared-major-release` for a release whose declaration does not waive
  deprecation;
- claims another exemption for a change a release with a waiver carries;
- names a release once it, or a later one, is out. A declaration covers the one
  release it names.

It holds every unreleased record to these, so a declaration or its waiver cannot
be withdrawn while a record relies on it. An unreleased record can still be
corrected, and may name another declared major release, but once it has landed
naming one the gate refuses an edit that stops it naming any.

The gate does not make every breaking change name the release. It demands an
exemption, or an earlier deprecation, only for the finding kinds in
`DEPRECATION_REQUIRED_KINDS` in `scripts/contract_diff.py`: removals, new
requirements, narrowed inputs and changed defaults. Any other caller adaptation
passes with a `minor` record that names no release, whether the comparison reports
it or cannot see it. Its author names the release and claims the exemption without
being made to, and review checks that. Examples the comparison reports but does not
hold:

- an error code an MCP tool no longer publishes (`error-code-removed`);
- a response or other reference pointed at a schema of a different shape, even one
  that lacks fields the old one had (`ref-retargeted`). A REST error code replaced
  by another in the same union is one of these, while the old code's schema stays
  in the specification;
- a schema replaced by one that is not comparable, such as `true`
  (`schema-changed`);
- a renamed operation id (`operation-id-changed`);
- changed security requirements (`security-changed`).

## What a change may not do

A change fails the gate if it deletes a record, edits a record a release has
published, or edits the manifest's `revision_history`. A record can still be
corrected until a release publishes it.

The release procedure is in `docs/process/substrate-releases.md`.

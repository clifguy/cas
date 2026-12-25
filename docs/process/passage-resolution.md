# Evaluating passage resolution

## Reproduce the public control

From a locked test environment run

```sh
.venv/bin/python -m scripts.evaluate_passage_resolution synthetic
```

This uses the invented diary entries and judgments in
`tests/fixtures/passage_resolution.yaml`, an in-memory cache, and deterministic
word vectors. It compares the same section, paragraph and combined indexes
using mean reciprocal rank, top-one success and recall at ten. It provides
a repeatable arithmetic control. It cannot establish how a trained model
will perform on a collection. No database, credentials or download are needed.

## Run a private comparison

Obtain the collection owner's permission for a specific population, query
set and run first. Use a dedicated OS account and private local storage per
owner, with no sync, CI artifact collection or shared log forwarding. Use
the locked environment with the pinned Nomic model already available offline
in the account's model cache. Install matching PostgreSQL server tools and
pgvector. Use a trusted PATH. Run from the reviewed checkout, with no other
process modifying the inputs or their ancestors.

Create two separate mode-0700 directories outside all checkouts. Use absolute
physical paths without links, and a fresh empty output directory. Keep the
output path short enough for the server's local socket (at most 65 bytes).
The input directory contains three ordinary files owned by this account.

* `settings.json` contains exactly five fields. `owner` and `deployment` label the
  approved environment. `source_dsn` is the explicit connection string for
  a SELECT-only source role. Specify a single host, numeric port, user and database explicitly.
  Service profiles and host address overrides are refused.
  `vault` selects a schema and `states` is the nonempty list of lifecycle
  states defining the population. Keep connection details private.
* `queries.yaml` contains a single `corpus` matching the configured vault and
  a `queries` list. Use the fixture's row shape, unique nonempty string IDs, zero-based
  paragraph indexes and explicit `tuning` and `held_out` splits. A missing
  split assigns every fourth row starting with the first to tuning. A struck
  row is omitted. Keep at least one scoreable query in each split.
* After reviewing the exact query file, the reviewer creates a new
  `approval.json` containing `approved_by`, `approved_at` (UTC timestamp)
  and `sha256` (lowercase hex of the file bytes). The digest detects changes.
  Establish the reviewer's authority and the record's provenance separately.

```sh
.venv/bin/python -m scripts.evaluate_passage_resolution private "$INPUT" "$OUTPUT"
```

The source connection holds one read-only snapshot. Plan for the duration
of a long read transaction. Each phase verifies every stored passage and
authored document vector against fresh embeddings and records the count
and minimum agreement separately. This can be expensive. Use contiguous
text projections only. Separate authored values such as spreadsheet cells
are refused when their display text differs or the value is empty.
Oversized model inputs stop the run. When only the reconstructed answer
exceeds a limit, its answer-alone score and dilution flag are null. The
query still counts toward retrieval metrics.

A new temporary PostgreSQL instance runs with a
private Unix socket and no TCP listener. The harness accepts no writable
connection setting. Tuning, answer comparisons and the budgeted and capped
rankings use this local server's pgvector cosine operator. Stored passage
vectors stay attached to their source positions. Only fresh embeddings
share the text cache. Allow time for repeated batches of vector comparisons.
The harness copies selected rows into this disposable store, tunes
on the tuning split, freezes the settings, and scores held-out queries.
Treat everything in `run` as private, including logs, source metadata, query
text, scores, counts, cache, report and checksums. Verify a successful exit
and the `complete` digest against `results.json`. Retain the matching source
snapshot under the owner's retention policy for exact reproduction. The
source identities in the results alone cannot reproduce a changing vault.

## Recovery and migration

On failure inspect only the private diagnostics. A refusal before setup
writes no diagnostics file. A hard interruption can leave a server and data
directory under the run. Verify the process and data directory belong to
that run before stopping it with the matching PostgreSQL tools. Preserve
the interrupted directory for review. Never redirect recovery to the
source server. Resolve missing settings, stale approvals or model mismatches
before requesting another held-out run. Use new output storage every time.

Preserve historical approvals, snapshots and results unchanged in their
original owner's private archive. Label analysis of those files as historical
reuse. Do not import an old cache or pool evidence across owners. A fresh
validation requires a separately authorized run and retained input identities.

## Disclosure

Review the fixed method vocabulary in the command implementation. Only with
explicit owner authorization for that exact text, invoke
`export-method --owner-reviewed` in place of `synthetic`. This prints only the
fixed arm and metric names. It takes no run input and publishes nothing.
Review the output before sharing. No real results, even aggregates, are
eligible for this export. Keep private files out of Git, CI and issue text.

The normal tests use invented inputs. To exercise actual cluster startup and
teardown as well, set `PASSAGE_TEST_LOCAL_CLUSTER=1` and `PASSAGE_TEST_ROOT`
to a short absolute physical temporary directory outside Git when running the
passage-resolution tests with the documented disposable test database.

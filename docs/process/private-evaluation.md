# Private evaluation runs

Use this to run a retrieval experiment on a real SAGE vault and be able to trust the
result. Every query sees the same unchanging data, the settings are fixed before the
run, and the evidence records what ran and on what. A run cannot change the vault, and
your documents, settings and results stay in directories only you can read.

The software supplies the boundary. The measurement is an *experiment* registered
in `scripts/private_evaluation/experiments.py`. The built-in `population-check`
confirms that each query's expected documents belong to the selected population.
It measures nothing else, and is the right first run. For ranked results use
`retrieval-baseline` (§9) to compare stored and rebuilt copies,
`passage-treatments` (§10) to compare alternative passage indexes,
`passage-comparison` (§11) to tune and judge them on separate queries, or
`ranking-variants` (§12) to compare ways of ranking one index, with or without a
reranking model (§13).

Every command has the form `python -m scripts.private_evaluation <command>`. A
command prints one fixed sentence. It never prints a path, a setting or a result,
so its output is safe to paste elsewhere. Details of a run go to `diagnostics.log`
inside that run, which is private.

## 1. Create the two directories

You need an **input** directory and an **output** directory. Each must

- be given as an absolute path that contains no symbolic link,
- belong to you, with mode `0700`,
- be outside every Git repository and worktree, and
- not contain the other.

```sh
mkdir -m 700 "$HOME/evaluation-input" "$HOME/evaluation-output"
```

Keep both out of folders that a cloud service synchronizes. The software cannot
detect those. Keep the output path short: a database socket is created below it,
and operating systems limit the length of a socket's path.

Reuse the same output for later runs. Each run gets its own directory in `runs/`.
Nothing else is written there, and no command publishes a result.

## 2. Create a login that can only read

A run is refused if its login could change the source, even though it reads inside
a read-only transaction. An administrator of the source database creates the login
once. Replace the three names:

```sql
CREATE ROLE evaluation_reader LOGIN;
GRANT CONNECT ON DATABASE sage TO evaluation_reader;
GRANT USAGE ON SCHEMA my_vault TO evaluation_reader;
GRANT SELECT ON ALL TABLES IN SCHEMA my_vault TO evaluation_reader;
```

Set its password with `\password evaluation_reader` in `psql`, so that the
password does not reach the statement log.

The check covers every schema in the database and every role the login could switch
to. It refuses administrative rights, the right to create objects, and the right to
change or maintain any table, or to change any column or sequence. If a database was created before PostgreSQL 15,
every login may be able to create objects in `public`. Run
`REVOKE CREATE ON SCHEMA public FROM PUBLIC` only after confirming that nothing else
relies on it.

PostgreSQL lets every login create temporary tables and large objects, and the check
does not refuse that. Experiments cannot use it: they read through a handle that
accepts queries only, inside a transaction that refuses writes.

The check does not inspect functions. Do not grant this login a function that
changes data with its owner's rights.

## 3. Write the inputs

Every file in the input directory needs mode `0600`.

`settings.json` has exactly these fields. There are no defaults:

```json
{
  "format": 1,
  "source": {
    "host": "localhost",
    "port": 5432,
    "user": "evaluation_reader",
    "database": "sage",
    "sslmode": "disable"
  },
  "vault": "my_vault",
  "lifecycle_states": ["active", "completed"],
  "population": "all",
  "experiment": "population-check",
  "parameters": {},
  "model": null,
  "postgres_bin": "/opt/homebrew/opt/postgresql@17/bin"
}
```

- `source` names one server. A server that is not on this machine needs `sslmode`
  `require` or `verify-full`. Prefer `verify-full`: only it confirms the server's
  identity. Environment variables, service files and password files are ignored.
- `lifecycle_states` must be states the vault declares.
- `population` is `"all"`, meaning every document in those states, or a list of
  document ids. A run is refused if any listed id is absent or in another state.
- `model` is `null`, or an object with a `name` and an exact `revision`.
- `postgres_bin` holds the `initdb` and `postgres` programs for the disposable
  server (§5). Experiments that create a vault there also need the extensions
  described in [Local Postgres runtime](postgres-local-runtime.md).

`queries.json` holds the approved queries. Each needs a unique text `id`. The other
fields depend on the experiment. `population-check` needs `targets`:

```json
{"queries": [{"id": "q1", "targets": ["0a1b2c3d_example_document"]}]}
```

`password` holds the login's password, if it has one. It is never copied, logged or
hashed.

## 4. Approve them

Read both files, then record your approval:

```sh
python -m scripts.private_evaluation approve "$HOME/evaluation-input" "Example Reviewer"
```

This writes `approval.json` with the reviewer, the time, and a digest of each file.
Any later change to either file invalidates it. The command never replaces an
approval. To approve changed files, first move the old `approval.json` away.

The approval records a decision. It is not a signature, and anyone using your
account could write one.

## 5. Run and verify

```sh
python -m scripts.private_evaluation run "$HOME/evaluation-input" "$HOME/evaluation-output"
```

```sh
python -m scripts.private_evaluation verify "$HOME/evaluation-output" <name>
```

A run reads the source through one unchanging snapshot. Database writes go to
a new PostgreSQL server created inside the run, reachable only
through a private socket, and deleted at the end. For the duration, SAGE's defaults
for its database and its vault directory, and the home directory, point inside the
run.

The run's name is its directory under `runs/`. A finished run contains:

| File | Contents |
|---|---|
| `settings.json`, `queries.json`, `approval.json` | Exact copies of the inputs |
| `queries.jsonl` | One outcome for each query: scored, or excluded with a reason |
| `copies.json` | Initial copy counts and optional document differences for retrieval-baseline |
| `treatments.json` | Copy counts, rebuild marks and index accounts for passage-treatments and passage-comparison |
| `rankings.json` | Copy counts and every variant's full settings for ranking-variants |
| `comparisons.json` | Each variant's differences from the control, by query type and measure, for ranking-variants |
| `reranking.json` | Settings, peak memory and differences from the starting order, for ranking-variants with a reranking model |
| `frozen.json` | Tuning scores, choices, rule and input digests for passage-comparison |
| `results.json`, `report.md` | Held-out comparisons, recommendations and diagnostics for passage-comparison |
| `manifest.json` | Source documents and hashes, software versions, the model's name and revision, digests, times |
| `stack-config.yaml` | The SAGE configuration used during the run |
| `complete.json` | A digest of every evidence file, written last |
| `failed.json` | Only when a run did not finish: the outcome, the reason for a refusal, and the types and code locations of the errors, without their messages |
| `diagnostics.log` | Everything the run printed. Not covered by a digest. A database error in it can quote a copied row |

A run without a valid `complete.json` is not evidence. `verify` recomputes the
digests. It detects damage and accidental edits. It does not detect someone who
rewrites both the evidence and its record.

Private evaluation refuses to run on a hosted CI runner, where logs and artifacts
can be public. To evaluate a vault that only the hosting network can reach, see
[Evaluating a hosted vault](hosted-evaluation.md).

## 6. Recover an interrupted run

`Ctrl-C` or a termination signal stops the disposable server, removes its data and
records the run as interrupted. A signal that arrives while the server is being
created or removed takes effect when that step ends. No action is needed.

To keep a long run going after its terminal closes, start it with `nohup`.

An experiment stops at its next `await`. One that computes for a long time without
awaiting delays the stop until it does.

If the process was killed outright, or the machine stopped, run:

```sh
python -m scripts.private_evaluation recover "$HOME/evaluation-output" <name>
```

This stops that run's server if it is still running, releases its shared memory
segment, removes its data and records the run as abandoned. It never touches another
server and never completes a run. Start a new run instead.

If it refuses because the server's shared memory is in use, part of that server is
still running and the data is kept. [Local Postgres runtime](postgres-local-runtime.md)
§5 explains how to tell that process from the live server's and stop it. Then run the
command again.

If a new server reports that it cannot create shared memory, earlier servers left
segments behind. [Local Postgres runtime](postgres-local-runtime.md) §5 explains how
to recognize and remove them.

## 7. Add an experiment

Write an asynchronous function and add it to `REGISTRY` under the name that settings
will use. Register its input checks in `VALIDATORS` to run them before opening the source.
The experiment receives a `RunContext`, reads through `context.source`, writes through
`context.server`, and records exactly one outcome for each query in `context.log`.

A vault configuration read from the source can name the live vault's directories.
Replace those paths before using it with SAGE code in a run.

Experiments are trusted code. The boundary prevents mistakes, such as writing to the
source or printing a query. It is not a sandbox against hostile code.

## 8. What this does not protect

- Other programs running under your account, and administrators of the machine, can
  read everything here.
- Backups and file-system snapshots can keep copies of private files, including the
  disposable server's data after it is deleted.
- Nothing is deleted on a schedule. Remove old runs yourself.
- The source's own logs may record the queries an experiment sends.
- A model provider receives whatever an experiment sends to it. Model downloads are
  switched off during a run, but other network access is not blocked.

## 9. Compare stored and rebuilt retrieval

Start with a few documents and queries. Use the same read-only login and private
directories as above. Confirm the population first. The disposable PostgreSQL
installation needs pgvector and the source database's locale. Install the locked
dependencies and have the pinned model snapshot in the local cache before running.
The run disables model downloads. A rebuild can embed many passages on the CPU.

Keep the source, vault, server binaries and lifecycle settings from §3. Replace
the following fields in `settings.json`, using actual document IDs in your private
file. Set `rebuild` to false to measure just the stored copy.

```json
{
  "experiment": "retrieval-baseline",
  "population": ["00000001_alpha", "00000002_beta"],
  "parameters": {"limit": 10, "cutoffs": [1, 5, 10], "rebuild": true},
  "model": {
    "name": "nomic-ai/nomic-embed-text-v1.5",
    "revision": "e9b6763023c676ca8431644204f50c2b100d9aab"
  }
}
```

All three parameters are required. Use a limit from 1 to 100 and distinct
positive integer cutoffs no greater than the limit. In `queries.json`, give each
query a unique string ID, text of at most 32,768 characters, a type for grouping
and one or more target IDs.
Optional `sections` are nonnegative integer judgments. Scoring uses document IDs.
Optional `filters` use the supported service retrieval fields. Omit unused fields.

The service modes support `provenance.created_client`, `provenance.created_agent`,
`provenance.last_modified_client` and `provenance.last_modified_agent`. These
read only the document's own row. Validation refuses any non-null
`provenance.created_by` or `provenance.last_modified_by` before opening the source
connection or initializing PostgreSQL. This includes keys and display names. Production resolves
those values using every document and link in the vault, including rows outside
the copy. To restrict a search to an author, list that author's document IDs in
`filters.document_ids`. An explicit null on either principal field still tests
the document's own value.

```json
{"queries": [
  {"id": "q1", "type": "topic", "text": "marsh",
   "targets": ["00000001_alpha"], "sections": [0],
   "filters": {"document_ids": ["00000001_alpha", "00000002_beta"]}}
]}
```

Review and approve the new inputs, then run and verify as in §§4–5. Compare
results with a production search using the same supported filters and selected documents.
A partial population adds a document filter, which can change how many candidates
the service fetches. A whole vault adds none. An explicit document list is
intersected with the population. An empty intersection or any target outside
the population excludes the query with `target_outside_population`.

### Read the two baselines

`stored` preserves the selected rows and vectors from one snapshot. `rebuilt`
uses a separate database, clears old vectors and reconstructs passages and
title embeddings from stored text. It retains the document visibility fields.
It does not open source files or generate new abstracts. `not_redivided` marks
cell evidence that kept its passages. `no_stored_configuration` means the
rebuild used default selection limits. Production can instead use the vault's
adapter settings. Rebuilt titles must fit the model input bound. Production
also checks the document allowance, so a smaller custom token budget can
leave a title without a vector even when the rebuild embeds it.

In `queries.jsonl`, each scored query records the ranked rows for each copy. Raw semantic search uses vector distance.
Raw hybrid adds keyword ranking through reciprocal rank fusion. Raw modes
accept `doc_type`, `lifecycle_status`, `project` and `document_ids`. Other filter
fields, such as `tags`, make both raw modes inapplicable, recorded as JSON
`null`. Service semantic and service hybrid call full discovery, including
visibility, metadata and abstract boosts and lifecycle ordering.
Rows show the ID, score, heading, matched counts, title-only status and a
digest of the excerpt. The title-only mark includes authored tag matches.
A null count means the mode did not report it. A zero count indicates no
match of that kind. Only raw rows carry a section index. Under `scores`,
read the first relevant rank, reciprocal rank and success at each cutoff.
A miss has null rank and zero reciprocal rank.

`copies.json` records initial copy counts and server versions. With a rebuild,
`documents` lists per-document marks and observed `differences`. Boundaries
give passage index, section index and character length. Each copy counts
unmatched passages separately. Vector values and PostgreSQL cosine distances
are compared only for equal embedding inputs, paired in reading order.
A null distance means cosine was undefined. A distance of zero can occur for
unequal vectors. Vector presence, filter and indexing differences follow text
offsets across passage splits. No selection history is inferred.

Under `changes`, compare membership and relative order separately. Scores,
counts, headings and section indices, excerpt digests and title-only status
are compared for shared hits. `differences` names changed documents in either
result. `outside_count` counts other documents with observed differences.
When the result changes and this count is positive, `through_rank` flags a
possible ranking effect. These observations alone cannot establish causation
or determine which result is better.

## 10. Compare passage indexes

Use the setup and query format in §9. Set `experiment` to `passage-treatments`
and replace `parameters` with a comparison like this one.

```json
{
  "limit": 10,
  "cutoffs": [1, 5, 10],
  "treatments": [
    {"name":"short","kind":"smaller","tokens":128,"allowance":"production"},
    {"name":"mixed","kind":"combined","paragraph_minimum":0,"cap":100,"allowance":"none"},
    {"name":"all","kind":"production","allowance":"none"}
  ]
}
```

The control, `production`, is a fresh rebuild. Allow disk space for the rebuilt
database and one complete copy per treatment, plus the extra rows and indexes.
Give each treatment a unique name of 1–40 lowercase ASCII letters, digits or
hyphens. The control name is reserved.

- `smaller` replaces the passage vectors. `combined` keeps the original passages
  in the selection alongside finer ones. The two sets share one allowance.
  Choose either a positive `tokens` limit for body text or a `paragraph_minimum`
  in tokens. Zero separates paragraphs. The heading still has to fit the model.
  An optional positive `cap` spreads the retained finer units across a document
  before selection. In a combined index the cap spares original passages.
- The `production` kind keeps the original division and takes neither a cap nor
  a size. It requires `allowance` of `none` so you can measure the effect of
  lifting the budget alone. For the other kinds, choose `production` for the
  usual selection or `none` to embed every visible input that fits.

Keyword rows and titles stay fixed. This compares vector indexing only. It cannot
predict the effect of changing keyword indexing too. Read `treatments.json` for
copy counts, rebuild marks and each arm's settings, distinct inputs, token costs
and coverage. Each unit lists its row index, section, start, exclusive end and
whether it has a vector. Offsets count characters from the start of the section.
Overlapping spans count once toward coverage. Crowded headings and explicit cell
evidence preserve the original division.

In `queries.jsonl`, compare ranks and scores for the same mode and query across
arms. A raw mode that cannot apply the filters is null. Passage counts, section
counts, headings, excerpts and the title-only mark can change even at the same
rank and score because more passages compete for the same nearest places.

## 11. Choose and judge a passage index

Start small. Each treatment needs a full copy, and a run with the real
embedding model can take much longer than these examples suggest. Only the
owner can decide to benchmark real documents. Follow the private setup,
approval, run and verification steps above. Use `passage-comparison` as
the experiment and specify all six parameters. For example,

```json
{
  "limit": 10,
  "cutoffs": [1, 5, 10],
  "treatments": [
    {"name":"short","kind":"smaller","tokens":128,"allowance":"production"},
    {"name":"wide","kind":"smaller","tokens":256,"allowance":"production"}
  ],
  "primary": {"mode":"raw-semantic","metric":"success@5","type":"topic"},
  "margin": 0.05,
  "minimum_queries": 20
}
```

Use the treatment rules in §10. Choose one of `raw-semantic`, `raw-hybrid`,
`service-semantic` or `service-hybrid`. Use `rr` for reciprocal rank or
`success@k` for a hit within an approved cutoff k. Before looking at scores,
decide what improvement would justify changing the index and what loss on
another type or in character coverage you could tolerate. One margin applies
to all three. It must be positive and at most one. On a success measure,
0.05 means five percentage points. Set an integer minimum of at least two
usable held-out queries per type, large enough to represent the range of
questions you care about. A small group can leave a wide interval.

Add a split to every query. Reserve independent questions for judgment.
Include the primary type in both groups, keep identical text in one group,
and use neutral query IDs, type labels and treatment names because they
appear in the report. For example, two entries in the queries array could be

```json
[
  {"id":"t1","type":"topic","split":"tuning","text":"Which tree grows here?","targets":["00000001_garden"]},
  {"id":"h1","type":"topic","split":"held_out","text":"What shades the path?","targets":["00000001_garden"],"answer":{"document_id":"00000001_garden","text":"A red oak shades the path."}}
]
```

An optional answer gives one target and an exact quotation for the dilution
check. Supply enough additional held-out questions to meet the minimum.
The run stops if either group lacks a usable primary score.

The highest tuning mean wins within each kind. Approval order breaks ties.
`frozen.json` records the choice, counts, means, rule, interval settings and
approved input digests. The run checks that file before searching held-out
questions on the rebuilt control and winners. Read `queries.jsonl` for each
outcome and split, `results.json` for the calculations and `report.md` for the
summary. Keep all of these private.

Read the main recommendation for each winner first. Each interval uses
10,000 paired resamples of whole queries. A primary group below the minimum
requires further study. Otherwise retain the control if the upper bound falls below
the margin or another sufficiently large type has an upper bound below the
negative margin. Adopt only when the primary lower bound exceeds zero, every
other approved type has enough queries and a lower bound at least as high as
the negative margin, and the embedded share has fallen by at most the margin.
If no document has body text, missing coverage blocks adoption but leaves
score-based reasons to retain or study further in force. Other uncertain
cases require further study. An unavailable comparison
cannot establish a gain or loss. Check exclusions, inapplicable filters,
gains and losses by ID, and storage and latency before acting.

The other modes are exploratory. Multiple comparisons make chance wins
more likely. This run holds keyword indexing fixed and times a local server.
A second look at the same held-out questions is no longer a fresh test.
A recommendation does not change production indexing.

## 12. Compare ways of ranking

This asks one stored copy the same questions under different ranking settings.
Nothing is rebuilt, and nothing here changes how production ranks. Use the setup
and query format in §9. Set `experiment` to `ranking-variants` and replace
`parameters` with a comparison like this one.

```json
{
  "limit": 50,
  "cutoffs": [1, 5, 10],
  "variants": [
    {"name":"no-abstract-boost","abstract_boost":false},
    {"name":"wide","pool":150},
    {"name":"newest-first","pool":150,
     "newest_first":{"similarity":0.9,"match_gap":0.1}}
  ]
}
```

`limit` is how many results are recorded. It never changes how deeply a variant
searches. `cutoffs` must include 10. Every variant is a hybrid search through the
full service, compared with `control`, whose name is reserved. The control ranks as
production ranks an unfiltered request for ten results, and its first ten are the
same documents in the same order with the same scores. Name each variant as in §10
and list only what differs from the control. At least one setting must differ.

| Setting | Control | Accepted | What it sets |
|---|---|---|---|
| `arm_depth` | 150 | 1–1000 | Documents the vector search and the keyword search each contribute |
| `pool` | 50 | `limit`–1000 | Combined documents the boosts and the newest-first rule see |
| `fusion_constant` | 60 | 1–1000 | How little first place counts over later places when the two are combined |
| `keyword_weight` | 1 | 0.1–10 | Weight of the keyword search against the vector search |
| `title_boost` | true | true, false | Whether title and tag matches go to the top |
| `abstract_boost` | true | true, false | Whether abstract matches are raised |
| `newest_first` | none | see below | Whether similar documents are put newest first |

The control's pool is 50, so `limit` can be at most 50. Title and tag matches join
the documents being ranked even when they are outside the pool.

### Put similar documents newest first

This rule runs after the other adjustments. It finds groups of documents that are
alike and match the query about equally well, and puts each group newest first in
the positions the group already holds. No other document moves. `similarity`, above
0 and up to 1, is the least cosine similarity between two documents' average passage
vectors. `match_gap`, from 0 to 1, is the largest difference between their vector
similarities to the query. Both must hold for every pair in a group.

A group never mixes a document that the keyword search matches with one it does not,
a title or tag match with one that is not, or a replaced version with a current
document. Only whether they match counts, not how strongly. An abstract match does not
count, so it does not hold a document's place. The date is `document_date`, or `source_modified_at` when that is missing. Undated documents and
documents without passage vectors stay where they are. Averages blur the
differences between long documents, so a threshold that suits short records may
group long ones too freely.

A result's recorded score is the one it had before the rule moved it, so scores in
such a variant need not fall in order. Give the rule a larger pool than the control
if the newest documents start well down the ranking, and include a variant with the
larger pool alone, as above, to tell the two effects apart. The thresholds in the
example are places to start, not findings.

### Judge recency

Add `newest_first` to a query to name at least two of its targets that should come
newest first.

```json
{"id":"q1","type":"recent-group","text":"pond survey",
 "targets":["00000001_spring","00000002_autumn"],
 "newest_first":["00000001_spring","00000002_autumn"]}
```

Choose the group yourself from what a reader would want. Do not take it from the
rule's own results. A conclusion about recency needs two types of query. One names
groups that should come newest first. The other has an older document as the right
answer. Without the first type a run shows only what favouring newer documents
costs, and without the second only what it gains.

### Read the comparison

`rankings.json` records the copy counts and every variant's complete settings. In
`queries.jsonl`, each scored query has, for every variant, the ids and scores of its
results and the same measures as §9. No headings or excerpts are kept. A query with
a group also has `recency`:

- `correct` of `counted` pairs had the newer document above the older one, and
  `share` is the first divided by the second. If only one of a pair was returned,
  the pair is correct only if that is the newer one. Pairs are not counted if their
  dates are equal, if either has no date, or if neither document was returned. The
  share is null when no pair counts.
- `newest_rank` is where the newest document came, or null if it was not returned.
  If several are equally new, it is the best placed. `newest_rr` is its reciprocal,
  zero when it was not returned and null when nothing in the group has a date.

`comparisons.json` pairs every variant with the control for each query type and
measure, with the intervals, gains and losses described in §11. `left_out` lists
queries with no value on one side or the other. Two variants can return different
documents and so count different pairs. Read `counted` beside each share.

Nothing is chosen or recommended. Comparing many variants makes a chance gain
likely, so tune settings on one set of queries and confirm the one you prefer on
fresh ones. For a query with filters, or a partial population, production searches to
a different depth. The control does not, so it matches production only for unfiltered
searches of a whole vault.

## 13. Reorder results with a model

A reranking model reads the query together with each of the first results and scores
how well they fit. This measures whether reading them that way puts the right answer
higher, and what it costs in time and memory. It is an optional part of
`ranking-variants`, so everything in §12 applies. Production search has no reranking
model, and nothing here adds one.

```json
{
  "limit": 50,
  "cutoffs": [1, 5, 10],
  "variants": [{"name":"wide","pool":150}],
  "rerank": {
    "start": "wide",
    "depth": 50,
    "text": "title-and-passage",
    "model": {
      "name": "cross-encoder/ettin-reranker-150m-v1",
      "revision": "025501c4e0f9bbeb4c5b198318e0089ff061cc14"
    }
  }
}
```

| Setting | Accepted | What it sets |
|---|---|---|
| `start` | `control` or a listed variant | The ranking whose results are reordered. `variants` may be empty if it is `control` |
| `depth` | 2–`limit` | How many of the first results the model reads. The rest keep their places |
| `text` | `passage`, `title-and-passage` | What the model reads of each result |
| `model` | The name and revision above | The only model accepted |
| `measured_peak_mib` | 1 or more | Peak memory of an earlier run. Required when `population` is `"all"` |

The new order is one more ranking, named `reranked`. No variant may use that name.
Both orders come from the same search. A replaced version stays below every current
document, as in production, and equal scores keep the order they started in.

### What the model reads

The passage is the one the search returned for that document, as stored. The first
passage of a section begins with the section's own heading line. The path of headings
above it is not added. A result found only by its title or tags has no passage, so the model reads its title
and tags under either setting. The model accepts 7,999 tokens for the query and text
together. A longer pair loses tokens from the end of its longer side and is still
scored.

### Prepare the model and the memory

Run on a computer that is not short of memory, and follow these steps in order.

1. Download the model once, about 600 MB. Runs never download anything.

   ```bash
   .venv/bin/python -c "from huggingface_hub import snapshot_download; snapshot_download('cross-encoder/ettin-reranker-150m-v1', revision='025501c4e0f9bbeb4c5b198318e0089ff061cc14', ignore_patterns=['onnx/*', 'openvino/*'])"
   ```

2. Check that no other large model is loaded, and that none will be during the run. An
   evaluation never loads the model that writes abstracts, but a SAGE server on the
   same computer does when it writes one. The run cannot detect this, so do not add
   or reprocess documents until it ends.
3. Run at least `depth` documents by name, including some of the longest, with real
   queries. The model reads only documents in the run, so fewer would take less time
   than a whole vault, and shorter ones less memory. Read `whole_run` under
   `peak_memory_mib` in `reranking.json`.
4. If that fits comfortably beside everything else on the computer, set
   `measured_peak_mib` to it and `population` to `"all"`, then approve the new settings.

With invented text on an Apple M4 Pro, reading 50 passages of 256 tokens took 2.5
seconds on four processor threads, and 50 of 512 tokens took 4.8 seconds. The process
peaked at about 1.1 GiB, or 2.3 to 2.6 GiB with a text at the token limit, before counting
the embedding model. Other processors differ.

### Read the reranking results

Each scored query in `queries.jsonl` has `reranked` beside the other rankings. The rank
of the first right answer before and after is `rank` under `scores`, for the `start`
ranking and for `reranked`. A result's score is the model's own and cannot be compared
with search scores. It is null below `depth`. `reranking` holds:

- `search_seconds`, the time of the starting search, and `seconds`, the time the model
  took. Loading the model is not counted.
- `read`, one entry for each result the model read, in the starting order: whether it
  was a `passage` or a `title`, the `tokens` of the query and text before any cut, and
  whether they were `trimmed`. The text itself is not kept.

`comparisons.json` compares `reranked` with the control. `reranking.json` compares it
with the `start` ranking, so the model's effect can be told apart from the variant's.
There, each measure's `control` value is the `start` ranking's.
It also holds the settings, the model's token limit and the process's peak memory
before the model loads and over the whole run. The PostgreSQL server's memory is not
included.

# Check retrieval on five invented documents

From the checkout root, run `uv sync --locked` and then
`.venv/bin/python -m scripts.retrieval_evaluation`. After installation the
command needs no network, database, model cache or vault. It accepts no
collection or connection arguments. Standard output is one JSON document.

For service semantic and hybrid results on a private population, follow the
[private evaluation guide](private-evaluation.md#9-compare-stored-and-rebuilt-retrieval).
The offline command runs only the two raw modes.

## Reading the scores

In `runs`, choose `production` or `whole-section`, then `raw-semantic` or
`raw-hybrid`. Both treatments read Markdown and index the same documents and
title surfaces in memory. Production uses the shared passage rule with a
48-byte budget. The control gives each short section enough room to stay
whole. Each axis counts occurrences of the words listed in `settings.concepts`.
Vectors have unit length unless all counts are zero. Hybrid uses the retrieval
service's reciprocal rank fusion with the in-memory store's substring matches.

For example, `surf` points along the water axis. The cliff note gives the
tower three sound words and the breaking waves one water word. Separate
passages give the waves a cosine of 1. Together they score 1/√10, behind
the canal note at 1/√2. The relevant cliff note drops from first to second.

Each query lists document IDs in rank order. `title_only` describes the first
hit. The first judged document earns reciprocal rank 1/rank. A miss has a
null rank and earns zero. Success at a cutoff is one if a judged document
appears by that position. The summary averages over every query of that type.

| Detail queries in fixture order | surf | tide | ember | saplings | Mean reciprocal rank |
|---|---:|---:|---:|---:|---:|
| Production semantic | 1 | 1 | 2 | miss | 0.625 |
| Production hybrid | 1 | 1 | 1 | miss | 0.750 |
| Whole section semantic | 2 | 2 | 2 | miss | 0.375 |
| Whole section hybrid | 2 | 1 | 1 | miss | 0.625 |

For production semantic, (1 + 1 + ½ + 0) / 4 = 0.625. Two of four succeed
at one and three at two. The lamp wins the light-axis tie by ID, but only
the fire contains “ember”. The young apple trees answer “saplings” even
though neither arm recognizes the synonym. All four theme queries rank a
target first, with “fruit” reaching only the orchard title. All four codes
miss in semantic search and rank first in hybrid.

## Adding a judgment

In `scripts/retrieval_evaluation/fixture.yaml`, add a unique nonempty string
`id`, a `text`, a query `type` and a nonempty list of `targets` from the
document map. Quote numeric-looking IDs. Optional `sections` are zero-based
annotations. Scoring uses documents. Check the text, work out all four ranks
and update the figures here and in `tests/test_retrieval_evaluation.py`.
Keep all examples invented.

## Limits

This checks scoring and sensitivity to passage division and mode. It cannot
establish PostgreSQL text search, stemming, heading weight, title, tag or
abstract boosts, recency or lifecycle order, real embedding quality or speed.
The substring search reads passages and omits title surfaces.

To tune a passage index and judge it on separate queries, see
[Choose and judge a passage index](private-evaluation.md#11-choose-and-judge-a-passage-index).

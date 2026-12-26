# Private evaluation runs

Use this to run an evaluation on your own SAGE vault while your documents,
settings, credentials and results stay in directories only you control. Several
owners can run the same software without sharing any of them.

The software supplies the boundary. The measurement is an *experiment* registered
in `scripts/private_evaluation/experiments.py`. The built-in `population-check`
confirms that each query's expected documents belong to the selected population.
It measures nothing else, and is the right first run.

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

The output belongs to one owner and one deployment, recorded in `owner.json` by the
first approved command that uses it. Reuse the same output for later runs. Use a
different one for another owner or deployment. If you approved the wrong name and
the output holds no evidence yet, start again with a new output directory.

| Output entry | Contents |
|---|---|
| `owner.json` | The owner and deployment this directory belongs to |
| `runs/<name>/` | One run: copied inputs, evidence, manifest, diagnostics |
| `history/<name>/` | Earlier evidence, copied unchanged |
| `cache/` | Vector caches, one for each vault, model, revision and size |
| `exports/<name>/` | Export candidates and their authorizations |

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
  "owner": "Example Owner",
  "deployment": "example-workstation",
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
python -m scripts.private_evaluation approve "$HOME/evaluation-input" --reviewer "Example Owner"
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

A run reads the source through one unchanging snapshot. Everything an experiment
writes goes to a new PostgreSQL server created inside the run, reachable only
through a private socket, and deleted at the end. For the duration, SAGE's defaults
for its database and its vault directory, and the home directory, point inside the
run.

The run's name is its directory under `runs/`. A finished run contains:

| File | Contents |
|---|---|
| `settings.json`, `queries.json`, `approval.json` | Exact copies of the inputs |
| `queries.jsonl` | One outcome for each query: scored, or excluded with a reason |
| `manifest.json` | Source documents and hashes, software versions, the model's name and revision, digests, times |
| `stack-config.yaml` | The SAGE configuration used during the run |
| `complete.json` | A digest of every evidence file, written last |
| `diagnostics.log` | Everything the run printed. Not covered by a digest |

A run without a valid `complete.json` is not evidence. `verify` recomputes the
digests and says whether the evidence is a fresh run or a historical copy. It
detects damage and accidental edits. It does not detect someone who rewrites both
the evidence and its record.

Private evaluation refuses to run on a hosted CI runner, where logs and artifacts
can be public.

## 6. Recover an interrupted run

`Ctrl-C` or a termination signal stops the disposable server, removes its data and
records the run as interrupted. A signal that arrives while the server is being
created or removed takes effect when that step ends. No action is needed.

An experiment stops at its next `await`. One that computes for a long time without
awaiting delays the stop until it does.

If the process was killed outright, or the machine stopped, run:

```sh
python -m scripts.private_evaluation recover "$HOME/evaluation-output" <name>
```

This stops that run's server if it is still running, removes its data and records
the run as abandoned. It never touches another server and never completes a run.
Start a new run instead.

If a new server reports that it cannot create shared memory, earlier servers were
probably killed and left segments behind. `ipcs -m` lists them. Restarting the
computer clears them.

## 7. Bring in earlier evidence

Put the earlier files in a private directory of their own (§1), then run:

```sh
python -m scripts.private_evaluation import-history "$HOME/evaluation-input" "$HOME/old-evidence" "$HOME/evaluation-output"
```

The input directory needs its current approval (§4), because the copy is stored under
the owner it names. The files are copied byte for byte, original approvals included, and the originals
are left alone. The copy is always labelled historical. It cannot become a fresh run
or be exported.

Caches are not converted or imported. A run builds its own for each owner, vault,
model, revision and size. If one is refused as damaged, delete that file and the next
run builds it again.

## 8. Export

Nothing leaves the output directory unless you release it, and only text fixed in
the source code can be released: an experiment's name, description and metric names.
Scores, counts, queries and document details cannot be exported.

1. Prepare a candidate from a verified fresh run:

   ```sh
   python -m scripts.private_evaluation export-candidate "$HOME/evaluation-output" <run name>
   ```

2. Read `exports/<name>/candidate.json`. To release it, write
   `authorization.json` beside it with mode `0600`:

   ```json
   {
     "authorized_by": "Example Owner",
     "authorized_at": "2026-01-01T12:00:00Z",
     "candidate_sha256": "<output of shasum -a 256 candidate.json>"
   }
   ```

3. Release it to a new file:

   ```sh
   python -m scripts.private_evaluation export-release "$HOME/evaluation-output" <export name> "$HOME/example-export.json"
   ```

The command writes that one file and uploads nothing.

## 9. Add an experiment

Register an `Experiment` with literal text for its name, description and metrics,
because those are exportable. Its function receives a `RunContext`, reads through
`context.source`, writes through `context.server`, and records exactly one outcome
for each query in `context.log`. Use `context.open_cache` for vectors.

A vault configuration read from the source can name the live vault's directories.
Replace those paths before using it with SAGE code in a run.

Experiments are trusted code. The boundary prevents mistakes, such as writing to the
source or printing a query. It is not a sandbox against hostile code.

## 10. What this does not protect

- Other programs running under your account, and administrators of the machine, can
  read everything here.
- Backups and file-system snapshots can keep copies of private files, including the
  disposable server's data after it is deleted.
- Nothing is deleted on a schedule. Remove old runs and caches yourself.
- The source's own logs may record the queries an experiment sends.
- A model provider receives whatever an experiment sends to it. Model downloads are
  switched off during a run, but other network access is not blocked.

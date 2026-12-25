"""Whole-vault teardown (permanently out-of-band per CAS-ADR-029/034).

Permanently retires one SAGE vault: drops the vault's Postgres schema (storage
tenancy is one schema per vault in the shared database, CAS-ADR-042), removes its
retained-source tree through the vault-source port,
removes the filesystem ``brain_root``, and evicts it from a live server's in-memory
registry. It is the asymmetric opposite of ``create_vault``: create is a
reachable, idempotent maintenance operation; delete is the most irreversible operation
in SAGE, so it is an out-of-band entrypoint, **not** an MCP tool or REST route
(CAS-ADR-034's uniform-auth maintenance surface carries no destructive API). This module
is unreachable from the SAGE Core API and MCP server by architectural invariant
(the import-topology test).

The ``delete_vault`` core is binding-agnostic -- the source-store and
storage-provisioner ports are injected -- so the same ordered envelope drives both
the local-profile CLI here (``main``) and the cloud in-VNet teardown job
(``sage.maintenance.delete_vault_cloud``), which injects the document-store binding
(a SharePoint library over Microsoft Graph) and the managed-identity Postgres
provisioner (CAS-ADR-043). A binding with no filesystem locator has its source tree
removed through the port by vault id; the filesystem removals below
apply only to the local binding's on-disk trees.

Safeguards:
- Dry-run is the default. ``--apply`` is required for any state change; it prints
  the exact schema and trees it would remove.
- The Postgres teardown is ``DROP SCHEMA IF EXISTS ... CASCADE`` against the shared
  database -- schema-scoped by construction, structurally incapable of
  ``DROP DATABASE`` (which would destroy every vault).
- Each filesystem target is realpath-resolved and asserted to be a strict
  descendant of the process-bound vault root (``get_vault_root``, CAS-ADR-043)
  before any ``rmtree``. The guard is per-target: a target resolving outside the
  root is refused for that target only -- left in place and recorded as skipped in
  the receipt -- while the in-root work (schema drop and enclosing-directory
  removal) still runs. An out-of-root tree is never deleted.
- A filesystem target that equals, contains or lies inside a directory of another
  stored vault is left in place and recorded as skipped in the same way. The other
  vaults are read from their stored configurations; if one cannot be read, the
  delete stops before anything is destroyed.
- ``--apply`` requires typed confirmation of the vault_id at the prompt. The only
  auto-confirm carve-out is the literal ``test`` vault -- the ephemeral, disposable
  instance a workstation or a CI runner provisions and discards. It is deliberately
  narrow: a persistent vault in a shared tenant does not qualify however disposable
  its contents, because the confirmation is what stops a mistyped id from reaching
  one. The carve-out is scoped to this interactive path: a non-interactive caller
  that delegates in here must enforce its own confirmation before it does, because
  this path's carve-out is not a safeguard for it.
- Snapshot-before-destroy is ON by default (``--no-snapshot`` opts out): a
  ``pg_dump`` of the schema plus a source-file manifest to a timestamped archive
  **outside** the vault root. A failed snapshot halts before any destruction.
- Audit-first: the deletion record is written (outside the vault) **before** the
  first destructive step, so the worst-case partial-failure outcome is "audit
  record, no delete", never "delete, no audit record". The graph/content schema
  drop and the filesystem removals are separate coordinated operations with no
  cross-store atomicity (CAS-ADR-042 weakest-binding). A caller whose working
  directory does not outlive the run injects ``record_sink``, which stores the
  record elsewhere before that first step; if it cannot, nothing is destroyed.
- Idempotent and resumable: already-missing pieces are tolerated (``IF EXISTS``
  drop and guarded-but-skipped removal); each recursive
  removal tolerates a concurrent writer repopulating a directory mid-removal
  (bounded retry, CAS-ADR-016); and a resume with the default snapshot ON tolerates
  an already-dropped schema (the schema dump is skipped). A deletion receipt is
  written outside the vault.

Usage::

    .venv/bin/python -m sage.maintenance.delete_vault \\
        --vault VAULT --reason TEXT [--apply] [--no-snapshot] [--snapshot-dir DIR]

The standalone CLI runs in its own process and cannot see a running server's
in-memory registry; stop or restart the server after a delete so no stale pool
outlives the dropped schema (the deleted vault vanishes on the server's next
discovery). The in-process eviction path (``registry``) is for callers that run in
the same process as the server that loaded the vault. On that path a vault on which
``migrate_vault`` is running is refused (exit code 5) before anything is snapshotted,
recorded or destroyed, and checked again at the eviction; retry once the migration
has returned.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import subprocess
import sys
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sage.maintenance._internal import resolve_vault_config
from sage.models.schemas import VAULT_ID_PATTERN
from sage.storage.postgres.schema import refuse_reserved_schema
from sage.vault_source_binding import (
    VaultRootEscapeError,
    remove_tree_tolerating_concurrent_writer,
    resolve_and_assert_within_root,
)

if TYPE_CHECKING:
    from sage.storage_binding import VaultStorageProvisioner
    from sage.vault_source_binding import VaultSourceStore

_TIMESTAMP_FORMAT = "%Y%m%dT%H%M%SZ"
_REFUSED_MID_MIGRATION = 5
_VAULT_ID_RE = re.compile(VAULT_ID_PATTERN)


def default_deletions_dir() -> Path:
    """The default snapshot + receipt folder: ``~/sage_vaults_deletions``.

    A sibling of the vault tree (``~/sage_vaults``) and the Postgres backup folder
    (``~/sage_vaults_backups``), and -- critically -- **outside** the vault root,
    so a vault's snapshot and deletion receipt survive the removal of the vault
    itself.
    """
    return Path.home() / "sage_vaults_deletions"


def build_schema_dump_argv(conninfo: str, schema: str, out_file: Path) -> list[str]:
    """Argv for a schema-scoped ``pg_dump`` in custom (``pg_restore``-able) format.

    ``-Fc`` is the custom archive format; ``--schema`` restricts the dump to the
    one vault's schema so a snapshot never carries another vault's rows.
    """
    return ["pg_dump", "-Fc", "--schema", schema, "-d", conninfo, "-f", str(out_file)]


def _run_pg_dump(argv: list[str]) -> None:
    """Run ``pg_dump``, raising ``CalledProcessError`` on a non-zero exit."""
    # argv is a fixed list built by ``build_schema_dump_argv`` (no shell, no
    # untrusted-string interpolation); the schema element is a validated
    # identifier. Mirrors the operator backup runner's ``subprocess.run`` call.
    subprocess.run(argv, check=True)  # noqa: S603


def _noop_sink(run_dir: Path) -> None:
    """The default snapshot sink: a no-op.

    Under the local profile the snapshot files ``delete_vault`` writes into
    ``run_dir`` are already durable (the dir is outside the vault root), so no
    further copy is needed. A profile whose snapshot dir is ephemeral -- the
    in-cloud teardown job's container filesystem -- injects a sink that copies the
    snapshot to a durable off-box store before any destruction.
    """


def _noop_record_sink(record: Path) -> str | None:
    """The default record sink: the record is already durable where it was written."""
    return None


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _append_jsonl(path: Path, record: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as f:
        f.write(json.dumps(record) + "\n")


def _source_manifest(storage_root: Path) -> list[dict]:
    """A flat manifest of the files under ``storage_root`` (relpath + size).

    Records what source files existed at delete time so the snapshot is a complete
    record alongside the schema dump. Missing root -> empty manifest.
    """
    if not storage_root.exists():
        return []
    entries: list[dict] = []
    for p in sorted(storage_root.rglob("*")):
        if p.is_file():
            entries.append({"path": str(p.relative_to(storage_root)), "size": p.stat().st_size})
    return entries


async def _evict_from_registry(registry: dict[str, Any], vault_id: str) -> bool:
    """Evict a loaded vault from a live in-process registry (the reload teardown sequence).

    Runs the same teardown order the registry reload uses -- stop the ingestion
    worker, close the timing flusher, then close the storage handle (releasing the
    per-vault Postgres pool) -- and drops the registry entry, so no stale pool or
    worker outlives the schema drop. Only reached when the delete runs in the same
    process as the server that loaded the vault; the standalone CLI passes no
    registry.

    The one departure from that order is the interruption stamp the worker stop
    normally writes for the work it drops. It is skipped here, and only here:
    the schema holding those documents is dropped moments later, so the stamp
    would be written to a store about to cease to exist and read by nobody.

    A vault on which ``migrate_vault`` is running is not evicted, and the call
    returns False. The check and the removal of the registry entry happen with
    no await between them, before any teardown, so no migration can start on
    the services once they are being torn down.

    Once the entry is gone a re-run can no longer reach these services, so each
    teardown step runs even when an earlier one raised; the first error still
    propagates and the delete reports it.

    The teardown is imported locally for the reason :func:`_refused_mid_migration`
    gives.
    """
    services = registry.get(vault_id)
    if services is None:
        return True
    if _refused_mid_migration(services):
        return False
    registry.pop(vault_id, None)
    from sage.mcp_init import close_vault_services

    await close_vault_services(services, restamp=False)
    return True


def _refused_mid_migration(services: Any) -> bool:
    """Report the refusal and return True while ``migrate_vault`` runs on ``services``.

    The import is local: only the in-process path reaches this, and the cloud
    teardown job keeps the API layer out of its import closure.
    """
    from sage.api.errors import VaultMigrationInFlightError

    try:
        services.ingestion_service.refuse_during_migration()
    except VaultMigrationInFlightError as exc:
        print(
            f"refuse: migrate_vault is running on vault {exc.detail['vault_id']} "
            f"(started {exc.detail['start_time']}); nothing was destroyed. "
            "Retry once it has returned.",
            file=sys.stderr,
        )
        return True
    return False


async def _directories_of_other_vaults(
    provisioner: VaultStorageProvisioner, vault_id: str, vault_root: Path
) -> list[tuple[Path, str]]:
    """The directories every other stored vault holds, each with that vault's id.

    Read from the stored rows, since the CLI has no registry, and without
    validating them, so an outdated configuration still protects its
    directories. A vault's own directory counts even when its row is missing. A
    schema no vault can be named after belongs to something else and holds nothing.
    """
    held: list[tuple[Path, str]] = []
    for other in await provisioner.list_vault_schemas():
        if other == vault_id:
            continue
        try:
            refuse_reserved_schema(other)
        except ValueError:
            continue
        held.append((vault_root / other, other))
        row = await provisioner.read_vault_config(other)
        section = row[0].get("vault") if row is not None else None
        if isinstance(section, dict):
            held += [
                (Path(section[key]), other)
                for key in ("storage_root", "brain_root")
                if section.get(key)
            ]
    return held


def _holder(target: Path, held: list[tuple[Path, str]]) -> str | None:
    """The first vault whose directory equals, contains or lies inside ``target``.

    Compares what the paths name on disk, so a spelling that differs by a link
    or by letter case still matches. A path that reaches its directory by way of
    ``target`` lies inside it too, since removing ``target`` would break the path.
    A directory that does not exist holds nothing.
    """

    def within(inner: Path, outer: Path) -> bool:
        return any(outer.samefile(p) for p in (inner, *inner.parents))

    target = target.expanduser().resolve()
    if not target.exists():
        return None
    for path, other in held:
        path = path.expanduser()
        if path.exists() and (
            within(target, path)
            or any(within(step.resolve(), target) for step in (path, *path.parents))
        ):
            return other
    return None


async def delete_vault(
    *,
    vault_id: str,
    source_store: VaultSourceStore,
    provisioner: VaultStorageProvisioner,
    vault_root: Path,
    snapshot_dir: Path,
    reason: str,
    apply: bool,
    snapshot: bool = True,
    pg_conninfo: str = "",
    registry: dict[str, Any] | None = None,
    input_fn: Callable[[str], str] = input,
    dump_runner: Callable[[list[str]], None] = _run_pg_dump,
    snapshot_sink: Callable[[Path], None] = _noop_sink,
    record_sink: Callable[[Path], str | None] = _noop_record_sink,
) -> int:
    """Tear one vault down through injected dependencies. Returns a process exit code.

    ``apply=False`` prints the plan and returns 0. ``apply=True`` runs the ordered
    envelope: per-target root-escape guard -> typed confirmation -> snapshot
    (default ON) -> check for directories other vaults hold -> audit record ->
    ``record_sink`` on it -> (in-process eviction) -> tree removal -> schema drop
    -> receipt -> ``record_sink`` on it. The sink stores one file durably and
    returns where, or ``None`` when the file is durable where it was written. A
    sink that raises on the audit record stops the run before anything is
    destroyed; one that raises on the receipt has it printed. Both exit 4. A filesystem
    target that escapes the bound root, or that another stored vault also holds,
    is skipped (left in place, recorded in the receipt) rather than aborting the
    teardown; the receipt marks each target removed or skipped. Every store/
    filesystem removal tolerates an already-absent target and a concurrent writer
    repopulating a directory mid-removal, and the snapshot skips its dump when the
    schema is already gone, so a re-run after a partial failure completes cleanly --
    even with the default snapshot ON. With a ``registry`` holding the vault, a
    running ``migrate_vault`` refuses the delete with exit code 5, both before the
    confirmation and again at the eviction; nothing is destroyed.
    """
    # The id names a filesystem segment and the schema to drop, so it is held to
    # the vault-id shape and refused if it names a reserved schema before any
    # path is joined or anything is planned.
    if not _VAULT_ID_RE.fullmatch(vault_id):
        raise ValueError(f"{vault_id!r} is not a well-formed vault id")
    refuse_reserved_schema(vault_id)
    config = await resolve_vault_config(provisioner, vault_id)
    storage_root = Path(config.vault.storage_root).expanduser() if config is not None else None
    brain_root = Path(config.vault.brain_root).expanduser() if config is not None else None

    snap_desc = f"ON -> {snapshot_dir}" if snapshot else "OFF (--no-snapshot)"
    print(f"Vault:            {vault_id}")
    print(f"  schema (DROP):   {vault_id}")
    print(f"  storage_root:    {storage_root}")
    print(f"  brain_root:      {brain_root}")
    if config is None:
        if source_store.has_local_tree:
            print("  Vault roots are unknown; only the schema will be removed.")
        else:
            print(f"  The document-store folder for {vault_id} and the schema will be removed.")
    print(f"  snapshot:        {snap_desc}")
    print(f"  reason:          {reason}")
    fs_targets: list[tuple[str, Path]] = []
    if storage_root is not None:
        fs_targets.append(("storage_root", storage_root))
    if brain_root is not None:
        fs_targets.append(("brain_root", brain_root))
    has_local_trees = config is not None and source_store.has_local_tree
    if has_local_trees:
        fs_targets.append(("vault_dir", vault_root / vault_id))
        held = await _directories_of_other_vaults(provisioner, vault_id, vault_root)
        for name, target in fs_targets:
            other = _holder(target, held)
            if other is not None:
                print(f"  {name} {target} is also held by vault {other}; it will be kept.")
    print()

    if not apply:
        print("(dry-run; pass --apply to execute)")
        return 0

    # A running migration writes through the storage the eviction closes and the
    # schema the drop removes. Refuse before anything is snapshotted, recorded or
    # destroyed; the eviction checks again, since the steps between here and it await.
    if registry is not None and vault_id in registry and _refused_mid_migration(registry[vault_id]):
        return _REFUSED_MID_MIGRATION

    # Per-target root-escape guard, before any change. A target that resolves
    # outside the bound vault root is refused for that target only -- left in
    # place and recorded as skipped -- rather than aborting the whole teardown,
    # so the in-root work (schema drop, config and enclosing-dir removal) still
    # runs. Refusal removes nothing.
    guarded: dict[str, Path] = {}
    skipped: dict[str, str] = {}
    for name, target in fs_targets:
        try:
            guarded[name] = resolve_and_assert_within_root(target, vault_root)
        except VaultRootEscapeError as exc:
            skipped[name] = str(exc)
            print(f"skip {name}: {exc}", file=sys.stderr)

    # Typed vault-id confirmation. The only auto-confirm is the ephemeral,
    # disposable ``test`` vault a workstation or CI runner provisions and
    # discards. Exact match, never a prefix or substring: a carve-out widened
    # here would disarm the confirmation for every vault whose id merely
    # resembles it. The carve-out is this interactive path's own, and is not a
    # safeguard for anything delegating in: such a caller must confirm before it
    # delegates, because this carve-out would otherwise skip the check on its
    # behalf without either side saying so.
    if vault_id != "test":
        typed = input_fn(f"To confirm PERMANENT deletion, retype the vault_id ({vault_id}): ")
        if typed != vault_id:
            print(
                "refuse: typed confirmation did not match vault_id. Aborting.",
                file=sys.stderr,
            )
            return 3

    run_dir = snapshot_dir / f"{vault_id}-{_now().strftime(_TIMESTAMP_FORMAT)}"
    run_dir.mkdir(parents=True, exist_ok=True)

    # Snapshot-before-destroy (default ON). A failed dump halts before any delete.
    # The schema dump is skipped when the schema is already gone (a resume after a
    # partial teardown): pg_dump errors against an absent schema, so gating on
    # schema_exists keeps a resume from having to pass --no-snapshot.
    if snapshot:
        if await provisioner.schema_exists(vault_id):
            try:
                dump_runner(build_schema_dump_argv(pg_conninfo, vault_id, run_dir / "schema.dump"))
            except Exception as exc:  # noqa: BLE001 -- operator tool surfaces any dump error
                print(
                    f"refuse: snapshot failed ({exc}); no destruction performed.",
                    file=sys.stderr,
                )
                return 4
        else:
            print(f"snapshot: schema {vault_id} already absent; skipping schema dump (resume).")
        if storage_root is not None:
            (run_dir / "sources_manifest.json").write_text(
                json.dumps(_source_manifest(storage_root), indent=2) + "\n"
            )
        # Push the snapshot to a durable off-box store when the profile's snapshot
        # dir is ephemeral (the cloud teardown job). A failed push halts before any
        # destruction, like a failed dump. The default sink is a no-op.
        try:
            snapshot_sink(run_dir)
        except Exception as exc:  # noqa: BLE001 -- operator tool surfaces any sink error
            print(
                f"refuse: snapshot sink failed ({exc}); no destruction performed.",
                file=sys.stderr,
            )
            return 4

    # Read again rather than reusing the plan's answer, so a configuration
    # stored while the confirmation waited still protects its directories.
    held_by: dict[str, str] = {}
    if has_local_trees:
        held = await _directories_of_other_vaults(provisioner, vault_id, vault_root)
        for name, target in fs_targets:
            # Brain and vault removal use the path resolved before the snapshot.
            # A symlink may now point elsewhere. Check the actual removal path too.
            other = _holder(target, held)
            if other is None and name in guarded and name != "storage_root":
                other = _holder(guarded[name], held)
            if other is not None:
                guarded.pop(name, None)
                held_by[name] = other
                print(f"skip {name}: it is also held by vault {other}", file=sys.stderr)

    # Per-target disposition, carried in both the audit record and the receipt:
    # an in-root target is removed, an out-of-root target or one another vault
    # holds is skipped (left in place), so a partially-retired vault is traceable.
    targets: dict[str, dict[str, str]] = {}
    for name, target in fs_targets:
        if name in guarded:
            targets[name] = {"path": str(target), "status": "removed"}
        elif name in held_by:
            targets[name] = {
                "path": str(target),
                "status": "skipped (held by another vault)",
                "detail": f"also held by vault {held_by[name]}",
            }
        else:
            targets[name] = {
                "path": str(target),
                "status": "skipped (outside bound root)",
                "detail": skipped[name],
            }
    # Record the source-tree removal for a binding without local filesystem targets.
    if not source_store.has_local_tree:
        targets["source_tree"] = {
            "path": vault_id,
            "status": "removed",
            "detail": "document-store source tree (no filesystem target)",
        }

    # Audit-first: record intent BEFORE any destruction, outside the vault.
    record = {
        "timestamp": _now().isoformat(),
        "operation": "delete_vault",
        "vault_id": vault_id,
        "schema": vault_id,
        "storage_root": str(storage_root) if storage_root is not None else None,
        "brain_root": str(brain_root) if brain_root is not None else None,
        "targets": targets,
        "snapshot_dir": str(run_dir),
        "reason": reason,
    }
    audit_path = run_dir / "deletion_audit.jsonl"
    _append_jsonl(audit_path, record)
    try:
        audit_location = record_sink(audit_path) or str(run_dir)
    except Exception as exc:  # noqa: BLE001 -- operator tool surfaces any sink error
        print(
            f"refuse: audit record not archived ({exc}); no destruction performed.",
            file=sys.stderr,
        )
        return 4

    try:
        # In-process eviction (only when a live registry holds the vault).
        if registry is not None and vault_id in registry:
            if not await _evict_from_registry(registry, vault_id):
                return _REFUSED_MID_MIGRATION

        if "storage_root" in guarded or not source_store.has_local_tree:
            source_store.delete_source_tree(
                vault_id, storage_root if source_store.has_local_tree else None
            )
        if "brain_root" in guarded and guarded["brain_root"].exists():
            remove_tree_tolerating_concurrent_writer(guarded["brain_root"])
        if "vault_dir" in guarded and guarded["vault_dir"].exists():
            remove_tree_tolerating_concurrent_writer(guarded["vault_dir"])
        await provisioner.drop_vault_schema(vault_id)
    except Exception as exc:  # noqa: BLE001 -- operator tool surfaces any teardown error
        print(
            f"error during teardown: {exc}; the deletion audit record is retained "
            f"at {audit_location}. Re-run to resume (the operation is idempotent).",
            file=sys.stderr,
        )
        return 4

    receipt = {**record, "completed_at": _now().isoformat(), "status": "deleted"}
    receipt_path = run_dir / "receipt.json"
    receipt_path.write_text(json.dumps(receipt, indent=2) + "\n")
    try:
        receipt_location = record_sink(receipt_path) or str(receipt_path)
    except Exception as exc:  # noqa: BLE001 -- operator tool surfaces any sink error
        print(
            f"error: vault {vault_id} was deleted and the deletion completed, but its "
            f"receipt was not archived ({exc}). The receipt:\n{receipt_path.read_text()}",
            file=sys.stderr,
        )
        return 4

    print(f"delete complete: vault {vault_id} removed. Receipt: {receipt_location}")
    return 0


async def _run(
    *,
    vault_id: str,
    reason: str,
    apply: bool,
    snapshot: bool,
    snapshot_dir: Path | None,
) -> int:
    from psycopg.conninfo import make_conninfo

    from sage.mcp_init import (
        load_stack_config_or_default,
        resolve_stack_storage_provisioner,
        resolve_stack_vault_source_store,
    )
    from sage.storage.postgres.pool import PostgresConnectionParams, build_conn_kwargs
    from sage.vault_management import bound_vault_root

    stack_config = load_stack_config_or_default()
    vault_root = bound_vault_root()
    source_store = resolve_stack_vault_source_store(stack_config, vault_root=vault_root)
    provisioner = resolve_stack_storage_provisioner(stack_config)

    pg = stack_config.postgres
    params = PostgresConnectionParams(
        host=pg.host,
        port=pg.port,
        database=pg.database,
        user=pg.user,
        sslmode=pg.sslmode,
    )
    pg_conninfo = make_conninfo(**build_conn_kwargs(params))

    return await delete_vault(
        vault_id=vault_id,
        source_store=source_store,
        provisioner=provisioner,
        vault_root=vault_root,
        snapshot_dir=snapshot_dir if snapshot_dir is not None else default_deletions_dir(),
        reason=reason,
        apply=apply,
        snapshot=snapshot,
        pg_conninfo=pg_conninfo,
        registry=None,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="sage.maintenance.delete_vault",
        description=(
            "Permanently delete one SAGE vault under the local profile: drop its "
            "Postgres schema, remove its filesystem trees, evict it from "
            "a live registry. Operator-only; dry-run by default."
        ),
    )
    parser.add_argument("--vault", required=True, help="Vault id to delete.")
    parser.add_argument(
        "--reason", required=True, help="Reason for the deletion (recorded in the receipt)."
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Apply the teardown. Without this flag, prints a plan and exits.",
    )
    parser.add_argument(
        "--no-snapshot",
        dest="snapshot",
        action="store_false",
        help="Skip the pre-destroy pg_dump + source manifest (snapshot is ON by default).",
    )
    parser.add_argument(
        "--snapshot-dir",
        type=Path,
        default=None,
        help="Where to write the snapshot + receipt (default: ~/sage_vaults_deletions).",
    )
    args = parser.parse_args(argv)
    return asyncio.run(
        _run(
            vault_id=args.vault,
            reason=args.reason,
            apply=args.apply,
            snapshot=args.snapshot,
            snapshot_dir=args.snapshot_dir,
        )
    )


if __name__ == "__main__":
    raise SystemExit(main())

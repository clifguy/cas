"""Convert an existing vault schema and declaration (CAS-ADR-063)."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import io
import json
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path

import yaml
from psycopg import Rollback, sql
from psycopg.types.json import Jsonb

from sage.build_info import BUILD_IDENTITY
from sage.config import (
    STORED_CONFIG_CONTEXT,
    VaultConfig,
    warn_on_retired_sections,
)
from sage.models.edge_registry import EdgeTypeRegistry
from sage.models.schemas import TraverseRequest
from sage.services.graph_ops import (
    TRAVERSE_ROW_CAP,
    GraphOpsService,
    _LineageCache,
    _ResolutionPathRecorder,
)
from sage.storage.postgres.graph_store import PostgresGraphStore
from sage.storage.postgres.pool import create_pool
from sage.storage.postgres.schema import (
    EDGE_TYPE_DEFINITIONS_TABLE,
    EDGE_TYPE_FUNCTIONS_AND_TRIGGERS,
    EDGES_EDGE_TYPE_FKEY,
    EDGES_EDGE_TYPE_POLICY_FKEY,
    STAGING_EDGES_EDGE_TYPE_FKEY,
    STAGING_EDGES_TYPE_INDEX,
    refuse_reserved_schema,
    seed_edge_type_definitions,
    vault_config_table_ddl,
)
from sage.storage_binding import PostgresVaultStorageProvisioner, stored_config_document


@dataclass
class ConversionReport:
    """One attempt's schema, data and read-back evidence."""

    vault: str
    database: str
    mode: str
    build: str = BUILD_IDENTITY
    config_source: str | None = None
    committed: bool = False
    document_count: int | None = None
    legacy_sections_ignored: list[str] = field(default_factory=list)
    legacy_sha256: str | None = None
    fingerprint_before: str | None = None
    fingerprint_after: str | None = None
    config_action: str | None = None
    schema_action: str | None = None
    definitions_created: dict[str, list[str]] = field(default_factory=dict)
    edge_counts_before: dict[str, dict[str, int]] = field(default_factory=dict)
    edge_counts_after: dict[str, dict[str, int]] = field(default_factory=dict)
    staged_counts: dict[str, int] = field(default_factory=dict)
    rows_stamped: dict[str, int] = field(default_factory=dict)
    anchors_set: dict[str, dict[str, int]] = field(default_factory=dict)
    retractions: list[dict[str, str]] = field(default_factory=list)
    refusals: dict[str, dict] = field(default_factory=dict)
    objects_added: list[str] = field(default_factory=list)
    samples: list[dict] = field(default_factory=list)
    error: str | None = None

    def print(self) -> None:
        print(json.dumps(asdict(self), indent=2))


_DEFAULT_ENTRIES = EdgeTypeRegistry.default().entries()
_OPTIONAL_NAMES = frozenset(
    entry.edge_type for entry in _DEFAULT_ENTRIES if entry.origin == "auxiliary"
)
_WRITABLE_NAMES = sorted(entry.edge_type for entry in _DEFAULT_ENTRIES if entry.writable)
_KEYS = (
    ("edges", "edges_edge_type_fkey", EDGES_EDGE_TYPE_FKEY),
    ("staging_edges", "staging_edges_edge_type_fkey", STAGING_EDGES_EDGE_TYPE_FKEY),
    ("edges", "edges_edge_type_policy_fkey", EDGES_EDGE_TYPE_POLICY_FKEY),
)
_STAMP = """
UPDATE edges e
   SET resolution_policy = d.resolution_policy,
       source_valid_from_version = CASE
           WHEN d.resolution_policy IN ('transitive_source', 'transitive_both')
           THEN e.source_id ELSE e.source_valid_from_version END,
       target_valid_from_version = CASE
           WHEN d.resolution_policy IN ('transitive_target', 'transitive_both')
           THEN e.target_id ELSE e.target_valid_from_version END
  FROM edge_type_definitions d
 WHERE d.name = e.edge_type AND e.resolution_policy IS NULL
 RETURNING e.edge_type, e.resolution_policy, e.source_valid_from_version,
           e.target_valid_from_version
"""
_REFUSED_EDGES = """
SELECT refusal.code, 'edges', e.id, e.edge_type
  FROM edges e LEFT JOIN edge_type_definitions d ON d.name = e.edge_type
 CROSS JOIN LATERAL (
    VALUES
       ('R1', d.name IS NULL),
       ('R2', d.origin = 'reserved'),
       ('R3', e.resolution_policy IS NOT NULL AND e.resolution_policy <> d.resolution_policy),
       ('R4', e.resolution_policy IS NULL
          AND d.resolution_policy IN ('transitive_source', 'transitive_target', 'transitive_both')
          AND (e.source_valid_from_version IS NOT NULL OR e.target_valid_from_version IS NOT NULL))
 ) AS refusal(code, hit)
 WHERE refusal.hit
UNION ALL
SELECT CASE WHEN d.name IS NULL THEN 'R1' ELSE 'R2' END, 'staging_edges', e.id, e.edge_type
  FROM staging_edges e LEFT JOIN edge_type_definitions d ON d.name = e.edge_type
 WHERE d.name IS NULL OR d.origin = 'reserved'
ORDER BY 1, 2, 3
"""


async def convert_vault(
    provisioner: PostgresVaultStorageProvisioner,
    vault_id: str,
    read_legacy: Callable[[], bytes | None],
    *,
    source: str,
    apply: bool,
    report: ConversionReport | None = None,
    local_path: Path | None = None,
    define: Sequence[str] = (),
) -> ConversionReport:
    """Convert the database without opening or changing the vault's source trees."""
    refuse_reserved_schema(vault_id)
    unknown = sorted(set(define) - _OPTIONAL_NAMES)
    if unknown:
        raise ValueError(
            "--define accepts only these optional types: " + ", ".join(sorted(_OPTIONAL_NAMES))
        )

    if report is None:
        report = ConversionReport(
            vault_id, provisioner.postgres_config.database, "apply" if apply else "dry-run"
        )
    schemas = await provisioner.list_vault_schemas()
    if vault_id not in schemas:
        raise ValueError(f"vault {vault_id!r} has no existing documents schema")
    row = await provisioner.read_vault_config(vault_id)
    if row is not None:
        config = _stored_config(row[0])
        report.config_action = "already stored"
        report.fingerprint_after = config.fingerprint()
        if schemas[vault_id] is True and not define:
            report.schema_action = "already migrated"
            return report
    else:
        config = _read_legacy_config(read_legacy, vault_id, source, local_path, report)

    document = stored_config_document(config)
    requests = await _sample_requests(provisioner, vault_id) if apply else []
    before = await _sample_traversals(provisioner, vault_id, config, requests, migrated=False)

    async with provisioner._plain_connection() as conn, conn.transaction() as transaction:
        await conn.execute(
            "SELECT pg_advisory_xact_lock(hashtext(%s))", (f"sage.schema_bootstrap:{vault_id}",)
        )
        await conn.execute(
            sql.SQL("SET LOCAL search_path TO {}, public").format(sql.Identifier(vault_id))
        )
        await conn.execute("LOCK TABLE edges, staging_edges IN ACCESS EXCLUSIVE MODE")
        await conn.execute(vault_config_table_ddl(vault_id))
        write = await conn.execute(
            "INSERT INTO vault_config (config) VALUES (%s) ON CONFLICT (singleton) DO NOTHING",
            (Jsonb(document),),
        )
        (saved,) = await (await conn.execute("SELECT config FROM vault_config")).fetchone()
        config = _stored_config(saved)
        report.fingerprint_after = config.fingerprint()
        if write.rowcount:
            report.config_action = "stored" if apply else "would store"
            if report.fingerprint_after != report.fingerprint_before:
                raise ValueError(f"vault {vault_id!r} configuration fingerprint changed in storage")
        else:
            report.config_action = "already stored"

        await conn.execute(EDGE_TYPE_DEFINITIONS_TABLE)
        references = _configuration_references(config)
        reasons = await _definition_reasons(conn, references, define)
        inserted = await seed_edge_type_definitions(conn, reasons)
        report.definitions_created = {name: reasons.get(name, ["built-in"]) for name in inserted}
        report.edge_counts_before = await _edge_counts(conn)
        report.staged_counts = dict(
            await (
                await conn.execute(
                    "SELECT edge_type, count(*) FROM staging_edges GROUP BY edge_type ORDER BY 1"
                )
            ).fetchall()
        )
        await _check_refusals(conn, references, report)
        await _stamp_edges(conn, report)
        await _install_enforcement(conn, report)
        report.edge_counts_after = await _edge_counts(conn)
        if (
            report.objects_added
            or report.rows_stamped
            or report.definitions_created
            or write.rowcount
        ):
            report.schema_action = "migrated" if apply else "would migrate"
        else:
            report.schema_action = "already migrated"
        if not apply:
            raise Rollback(transaction)

    if apply:
        report.committed = True
        row = await provisioner.read_vault_config(vault_id)
        if row is None:
            raise ValueError(f"vault {vault_id!r} configuration row is missing after commit")
        if _stored_config(row[0]).fingerprint() != report.fingerprint_after:
            raise ValueError(f"vault {vault_id!r} configuration fingerprint differs after commit")
        after = await _sample_traversals(provisioner, vault_id, config, requests, migrated=True)
        _compare_samples(requests, before, after, report)
    return report


def _read_legacy_config(
    read_legacy: Callable[[], bytes | None],
    vault_id: str,
    source: str,
    local_path: Path | None,
    report: ConversionReport,
) -> VaultConfig:
    report.config_source = source
    legacy = read_legacy()
    if legacy is None:
        raise ValueError(f"legacy configuration for vault {vault_id!r} was not found")
    report.legacy_sha256 = hashlib.sha256(legacy).hexdigest()
    if local_path is None:
        raw = yaml.safe_load(legacy)
    else:
        # Match the legacy local open(path) decoding and newline handling.
        with io.TextIOWrapper(io.BytesIO(legacy)) as stream:
            raw = yaml.safe_load(stream)
    # The legacy reader ignored this key, even if it resembles a valid declaration.
    if isinstance(raw, dict) and "edge_type_registry" in raw:
        del raw["edge_type_registry"]
        report.legacy_sections_ignored.append("edge_type_registry")
    warn_on_retired_sections(raw)
    config = _stored_config(raw)
    if local_path is not None and local_path.read_bytes() != legacy:
        raise ValueError(f"legacy configuration for vault {vault_id!r} changed during the read")
    if config.vault.id != vault_id:
        raise ValueError(f"vault.id {config.vault.id!r} does not match schema {vault_id!r}")
    report.fingerprint_before = config.fingerprint()
    if _stored_config(stored_config_document(config)).fingerprint() != report.fingerprint_before:
        raise ValueError(f"vault {vault_id!r} configuration fingerprint does not round-trip")
    return config


def _configuration_references(config: VaultConfig) -> set[str]:
    references = {
        transition.creates_edge
        for transition in config.lifecycle.transitions
        if transition.creates_edge is not None
    }
    for assignment in config.edge_inference.get("tier_assignments") or ():
        if isinstance(assignment, dict) and isinstance(assignment.get("edge_type"), str):
            references.add(assignment["edge_type"])
    return references


async def _definition_reasons(
    conn, references: set[str], define: Sequence[str]
) -> dict[str, list[str]]:
    used = await (
        await conn.execute(
            "SELECT DISTINCT edge_type, 'edge' FROM edges WHERE edge_type = ANY(%s) "
            "UNION ALL SELECT DISTINCT edge_type, 'staged candidate' "
            "FROM staging_edges WHERE edge_type = ANY(%s) ORDER BY 1, 2",
            (sorted(_OPTIONAL_NAMES), sorted(_OPTIONAL_NAMES)),
        )
    ).fetchall()
    reasons: dict[str, list[str]] = {}
    for name, reason in used:
        reasons.setdefault(name, []).append(reason)
    for name in sorted(_OPTIONAL_NAMES & references):
        reasons.setdefault(name, []).append("config reference")
    for name in sorted(set(define)):
        reasons.setdefault(name, []).append("--define")
    return reasons


async def _edge_counts(conn) -> dict[str, dict[str, int]]:
    rows = await (
        await conn.execute(
            "SELECT edge_type, resolution_policy, count(*) "
            "FROM edges GROUP BY edge_type, resolution_policy ORDER BY 1, 2"
        )
    ).fetchall()
    counts: dict[str, dict[str, int]] = {}
    for name, policy, count in rows:
        counts.setdefault(name, {})[policy if policy is not None else "null"] = count
    return counts


async def _check_refusals(conn, references: set[str], report: ConversionReport) -> None:
    refused = await (await conn.execute(_REFUSED_EDGES)).fetchall()
    definitions = {
        row[0]
        for row in await (await conn.execute("SELECT name FROM edge_type_definitions")).fetchall()
    }
    refused.extend(("R5", "config", name, name) for name in sorted(references - definitions))
    for code, table, row_id, name in refused:
        group = report.refusals.setdefault(code, {"count": 0, "sample_ids": []})
        group["count"] += 1
        if len(group["sample_ids"]) < 20:
            group["sample_ids"].append({"table": table, "id": row_id, "edge_type": name})
    if report.refusals:
        raise ValueError("vault conversion refused: " + ", ".join(sorted(report.refusals)))


async def _stamp_edges(conn, report: ConversionReport) -> None:
    report.retractions = [
        {"retraction_id": retraction_id, "retracted_edge_id": edge_id}
        for retraction_id, edge_id in await (
            await conn.execute("""
                SELECT r.id, e.id FROM edges r
                 JOIN edges e ON e.id = r.retracted_edge_id
                 JOIN edge_type_definitions d ON d.name = e.edge_type
                 WHERE r.edge_type = 'retracts' AND r.source_valid_from_version IS NOT NULL
                   AND e.resolution_policy IS NULL
                   AND d.resolution_policy IN (
                           'transitive_source', 'transitive_target', 'transitive_both'
                       )
                 ORDER BY r.id
            """)
        ).fetchall()
    ]
    for name, policy, source, target in await (await conn.execute(_STAMP)).fetchall():
        report.rows_stamped[name] = report.rows_stamped.get(name, 0) + 1
        counts = report.anchors_set.setdefault(name, {"source": 0, "target": 0})
        if source is not None and policy in ("transitive_source", "transitive_both"):
            counts["source"] += 1
        if target is not None and policy in ("transitive_target", "transitive_both"):
            counts["target"] += 1


async def _install_enforcement(conn, report: ConversionReport) -> None:
    (not_null,) = await (
        await conn.execute(
            "SELECT attnotnull FROM pg_attribute "
            "WHERE attrelid = 'edges'::regclass AND attname = 'resolution_policy'"
        )
    ).fetchone()
    if not not_null:
        await conn.execute("ALTER TABLE edges ALTER COLUMN resolution_policy SET NOT NULL")
        report.objects_added.append("edges.resolution_policy NOT NULL")
    for table, name, definition in _KEYS:
        (exists,) = await (
            await conn.execute(
                "SELECT EXISTS (SELECT 1 FROM pg_constraint "
                "WHERE conrelid = %s::regclass AND conname = %s)",
                (table, name),
            )
        ).fetchone()
        if not exists:
            await conn.execute(
                sql.SQL("ALTER TABLE {} ADD {}").format(sql.Identifier(table), sql.SQL(definition))
            )
            report.objects_added.append(name)
    (index,) = await (await conn.execute("SELECT to_regclass('idx_staging_edges_type')")).fetchone()
    await conn.execute(STAGING_EDGES_TYPE_INDEX)
    if index is None:
        report.objects_added.append("idx_staging_edges_type")
    existing = {
        row[0]
        for row in await (
            await conn.execute(
                "SELECT tgname FROM pg_trigger WHERE tgrelid IN "
                "('edges'::regclass, 'staging_edges'::regclass, 'edge_type_definitions'::regclass)"
            )
        ).fetchall()
    }
    for statement in EDGE_TYPE_FUNCTIONS_AND_TRIGGERS:
        await conn.execute(statement)
    report.objects_added.extend(
        name
        for name in (
            "trg_edge_type_definition_guard",
            "trg_edges_edge_type_writable",
            "trg_staging_edges_edge_type_writable",
        )
        if name not in existing
    )


async def _sample_requests(
    provisioner: PostgresVaultStorageProvisioner, vault_id: str
) -> list[TraverseRequest]:
    async with provisioner._plain_connection() as conn:
        rows = await conn.execute(
            sql.SQL("""
                SELECT source_id, target_id, edge_type FROM (
                    SELECT id, source_id, target_id, edge_type,
                           row_number() OVER (
                               PARTITION BY edge_type, (resolution_policy IS NULL) ORDER BY id
                           ) AS position
                      FROM {} WHERE edge_type = ANY(%s)
                ) candidates WHERE position <= 20 ORDER BY edge_type, id
            """).format(sql.Identifier(vault_id, "edges")),
            (_WRITABLE_NAMES,),
        )
        requests = []
        for source, target, name in await rows.fetchall():
            requests.append(
                TraverseRequest(start_id=source, edge_type=name, direction="outbound", depth=1)
            )
            if target is not None:
                requests.append(
                    TraverseRequest(start_id=target, edge_type=name, direction="inbound", depth=1)
                )
        return requests


@dataclass
class _Sample:
    visible: set[str]
    retractions: set[tuple[str, str]]
    truncated: bool


async def _sample_traversals(
    provisioner: PostgresVaultStorageProvisioner,
    vault_id: str,
    config: VaultConfig,
    requests: list[TraverseRequest],
    *,
    migrated: bool,
) -> list[_Sample]:
    if not requests:
        return []
    async with create_pool(
        provisioner._connection_params(search_path=f"{vault_id},public", request_pool=False),
        connection_class=provisioner._connection_class,
        environ=provisioner._conn_environ,
    ) as pool:
        store = PostgresGraphStore(pool)
        registry = (
            EdgeTypeRegistry.from_definitions(await store.list_edge_type_definitions())
            if migrated
            else EdgeTypeRegistry.default()
        )
        service = GraphOpsService(store, config, registry)
        samples = []
        for request in requests:
            recorder = _ResolutionPathRecorder()
            rows, truncated = await service._resolve_edge_rows(
                request, _LineageCache(store), recorder, row_cap=TRAVERSE_ROW_CAP
            )
            samples.append(
                _Sample(
                    {row["edge_id"] for row in rows},
                    {
                        (record.edge_id, record.retracted_edge_id)
                        for record in recorder.entries
                        if record.event_type == "retracts_applied"
                    },
                    truncated,
                )
            )
        return samples


def _compare_samples(
    requests: list[TraverseRequest],
    before: list[_Sample],
    after: list[_Sample],
    report: ConversionReport,
) -> None:
    listed = {(row["retracted_edge_id"], row["retraction_id"]) for row in report.retractions}
    for request, first, second in zip(requests, before, after, strict=True):
        result = {
            "start_id": request.start_id,
            "direction": request.direction.value,
            "edge_type": request.edge_type,
        }
        if first.truncated or second.truncated:
            result["status"] = "not compared"
        else:
            expected = first.visible - {
                edge_id for edge_id, _ in (second.retractions - first.retractions) & listed
            }
            if expected == second.visible:
                result["status"] = "matched"
            else:
                result.update(
                    status="unexpected",
                    added=sorted(second.visible - expected),
                    missing=sorted(expected - second.visible),
                )
        report.samples.append(result)
    if any(sample["status"] == "unexpected" for sample in report.samples):
        raise ValueError("unexpected differences in post-conversion traversals")


def _stored_config(document: dict) -> VaultConfig:
    return VaultConfig.model_validate(document, context=STORED_CONFIG_CONTEXT)


async def convert_all(
    provisioner: PostgresVaultStorageProvisioner,
    legacy_ids: Sequence[str],
    read_legacy: Callable[[str], bytes | None],
    *,
    source: Callable[[str], str],
    apply: bool,
    first: Sequence[str] = (),
    local_root: Path | None = None,
) -> int:
    """Dry-run the full inventory before applying single-vault transactions."""
    database = provisioner.postgres_config.database
    schemas = await provisioner.list_vault_schemas()
    inventory = set(legacy_ids)
    outcomes: dict[str, str] = {}
    skipped = False
    for name, migrated in sorted(schemas.items()):
        if name in inventory or migrated is None:
            continue
        if migrated is True:
            if await provisioner.read_vault_config(name) is not None:
                inventory.add(name)
            continue

        # Unmigrated schemas used to be read inside the per-vault dry run.
        # Only a successful read with no row can exempt one from conversion.
        report = ConversionReport(name, database, "dry-run")
        try:
            if await provisioner.read_vault_config(name) is not None:
                inventory.add(name)
                continue
            if name in first:
                continue  # The unknown --first check below owns the single refusal.
            async with provisioner._plain_connection() as conn:
                cursor = await conn.execute(
                    sql.SQL("SELECT count(*) FROM {}").format(sql.Identifier(name, "documents"))
                )
                (report.document_count,) = await cursor.fetchone()
        except Exception as exc:
            report.error = str(exc)
            outcomes[name] = "refused"
        else:
            skipped = True
            report.schema_action = "skipped: no configuration"
            outcomes[name] = report.schema_action
        report.print()
    vaults = sorted(inventory)

    async def attempt(vault_id: str, *, commit: bool) -> str:
        report = ConversionReport(vault_id, database, "apply" if commit else "dry-run")
        try:
            if vault_id not in schemas:
                raise ValueError(f"vault {vault_id!r} has no existing documents schema")
            await convert_vault(
                provisioner,
                vault_id,
                lambda: read_legacy(vault_id),
                source=source(vault_id),
                apply=commit,
                report=report,
                local_path=(
                    local_root / vault_id / "vault_config.yaml" if local_root is not None else None
                ),
            )
        except Exception as exc:
            report.error = str(exc)
        report.print()
        if report.error is not None:
            if any(sample["status"] == "unexpected" for sample in report.samples):
                return "converted with an unexpected traversal difference"
            if report.committed:
                return "converted, not compared: failed after the commit"
            return "apply failed" if commit else "refused"
        if report.schema_action == "already migrated":
            return "already converted"
        return "converted" if commit else "dry run passed"

    for vault_id in vaults:
        outcomes[vault_id] = await attempt(vault_id, commit=False)

    unknown_first = sorted(set(first) - outcomes.keys())
    for vault_id in unknown_first:
        report = ConversionReport(
            vault_id,
            database,
            "dry-run",
            error=f"--first vault {vault_id!r} is not in the inventory",
        )
        report.print()
        outcomes[vault_id] = "refused"

    # An empty listing can mean the legacy root is missing or misbound.
    failed = "refused" in outcomes.values() or (skipped and not legacy_ids)
    if apply and not failed:
        for vault_id in dict.fromkeys([*first, *vaults]):
            if outcomes[vault_id] == "already converted":
                continue
            if failed:
                outcomes[vault_id] = "not attempted"
                continue
            outcomes[vault_id] = await attempt(vault_id, commit=True)
            failed = outcomes[vault_id] not in {"converted", "already converted"}

    for vault_id, outcome in outcomes.items():
        # Quote the id so a malformed directory/item name cannot add log lines.
        print(f"{json.dumps(vault_id)}: {outcome}")
    return 2 if failed else 0


async def _run_local_all(*, apply: bool, first: Sequence[str] = ()) -> int:
    from sage.mcp_init import load_stack_config_or_default, resolve_stack_storage_provisioner
    from sage.vault_management import bound_vault_root

    report = ConversionReport("all", "unknown", "apply" if apply else "dry-run")
    try:
        provisioner = resolve_stack_storage_provisioner(load_stack_config_or_default())
        report.database = provisioner.postgres_config.database
        root = bound_vault_root()
        paths = {p.parent.name: p for p in root.glob("*/vault_config.yaml") if p.is_file()}
        return await convert_all(
            provisioner,
            list(paths),
            lambda name: paths[name].read_bytes() if name in paths else None,
            source=lambda name: str(root / name / "vault_config.yaml"),
            apply=apply,
            first=first,
            local_root=root,
        )
    except Exception as exc:
        report.error = str(exc)
        report.print()
        return 2


async def _run_local(vault_id: str, *, apply: bool, define: Sequence[str] = ()) -> int:
    from sage.mcp_init import load_stack_config_or_default, resolve_stack_storage_provisioner
    from sage.vault_management import bound_vault_root

    report = ConversionReport(vault_id, "unknown", "apply" if apply else "dry-run")
    try:
        provisioner = resolve_stack_storage_provisioner(load_stack_config_or_default())
        report.database = provisioner.postgres_config.database
        refuse_reserved_schema(vault_id)
        path = bound_vault_root() / vault_id / "vault_config.yaml"
        await convert_vault(
            provisioner,
            vault_id,
            path.read_bytes,
            source=str(path),
            apply=apply,
            report=report,
            local_path=path,
            define=define,
        )
    except Exception as exc:
        report.error = str(exc)
        return 2
    finally:
        report.print()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--vault", help="Existing vault id")
    mode.add_argument("--all", action="store_true", help="Convert all legacy and classified vaults")
    parser.add_argument(
        "--first",
        action="extend",
        nargs="+",
        default=[],
        metavar="ID",
        help="Vaults to convert first with --all, in the given order",
    )
    parser.add_argument("--apply", action="store_true", help="Commit the conversion")
    parser.add_argument(
        "--define",
        nargs="+",
        default=(),
        metavar="NAME",
        help="Define optional edge types even when they are unused",
    )
    args = parser.parse_args(argv)
    if args.all:
        if args.define:
            parser.error("--define requires --vault")
        return asyncio.run(_run_local_all(apply=args.apply, first=args.first))
    if args.first:
        parser.error("--first requires --all")
    return asyncio.run(_run_local(args.vault, apply=args.apply, define=args.define))


if __name__ == "__main__":
    raise SystemExit(main())

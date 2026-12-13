#!/usr/bin/env python3
"""Inventory edge vocabulary and rehearse a config-only migration on exports."""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
import sys
import tempfile
from collections import Counter
from pathlib import Path

import psycopg
from psycopg import sql

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sage.models.enums import EdgeType  # noqa: E402
from sage.services.edge_inference_rules import (  # noqa: E402
    InferenceVocabulary,
    inference_rule_issue,
    inference_tier,
)

_AUXILIARY = {
    "covers": "Workflow source addresses the content in the target.",
    "bundles_with": "Source groups the target into the same bundle.",
    "instantiated_from": "Source is a live-tracking instance of the target template.",
}
_RESERVED = frozenset({"sync_target", "authoritative_for"})
_COVERAGE = frozenset(
    {"configuration", "stored", "historical", "staging", "callers", "row_readback"}
)

_EDGE_FIELDS = frozenset(
    {
        "id",
        "source_id",
        "target_id",
        "edge_type",
        "resolution_policy",
        "source_valid_from_version",
        "target_valid_from_version",
        "valid_until_version",
        "retracted_edge_id",
        "created_at",
        "notes",
        "rationale",
        "rationale_kind",
        "synced_from_version",
        "synced_from_content_hash",
        "created_by",
        "created_by_name",
        "created_client",
        "created_agent",
        "source_lifecycle",
        "source_doc_type",
        "target_lifecycle",
        "target_doc_type",
    }
)
_STAGING_FIELDS = frozenset(
    {
        "id",
        "source_id",
        "target_id",
        "edge_type",
        "inference_evidence",
        "confidence_tier",
        "created_at",
    }
)


def _digest(value: object) -> str:
    payload = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(payload.encode()).hexdigest()


def _same_json(left: object, right: object) -> bool:
    """Compare JSON values without equating booleans with numbers like 1 or 1.0."""
    if left is right:
        return True
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(
            _same_json(value, right[key]) for key, value in left.items()
        )
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(
            _same_json(a, b) for a, b in zip(left, right, strict=True)
        )
    if isinstance(left, bool) or isinstance(right, bool):
        return False
    return left == right


def _assignments(config: dict) -> list | None:
    section = config.get("edge_inference")
    values = section.get("tier_assignments") if isinstance(section, dict) else None
    return values if isinstance(values, list) else None


def _identity(snapshot: dict) -> dict:
    deployment, vault_id = snapshot["deployment"], snapshot["vault_id"]
    if (
        not isinstance(deployment, str)
        or not deployment
        or not isinstance(vault_id, str)
        or not vault_id
    ):
        raise ValueError("deployment and vault_id must name the observed vault")
    return {"deployment": deployment, "vault_id": vault_id}


def _terminal_end(row: dict, terminal_states: dict) -> bool:
    for end in ("source", "target"):
        state = row.get(f"{end}_lifecycle")
        if state in terminal_states:
            doc_types = terminal_states[state]
            if doc_types is None or row.get(f"{end}_doc_type") in doc_types:
                return True
    return False


def _terminal_states(config: dict) -> dict:
    return {
        entry["value"]: entry.get("doc_types")
        for entry in config.get("lifecycle", {}).get("states", [])
        if entry.get("is_terminal")
    }


def _rows(snapshot: dict, field: str) -> list[dict] | None:
    value = snapshot.get(field)
    if value is None:
        return None
    required = _EDGE_FIELDS if field == "edge_rows" else _STAGING_FIELDS
    for row in value:
        omitted = required - row.keys()
        if omitted:
            raise ValueError(f"incomplete {field}: missing {', '.join(sorted(omitted))}")
        if not row["id"] or not row["edge_type"] or not row["source_id"]:
            raise ValueError(f"incomplete identity in {field}")
    ids = [row["id"] for row in value]
    if len(ids) != len(set(ids)):
        raise ValueError(f"duplicate ID in {field}")
    return sorted(value, key=lambda row: row["id"])


def _graph_evidence(snapshot: dict) -> dict:
    edge_rows = _rows(snapshot, "edge_rows")
    staging_rows = _rows(snapshot, "staging_rows")
    edges = snapshot.get("edges", {})
    staging = snapshot.get("staging", {})
    for name, counts in edges.items():
        stored, historical = counts["stored"], counts["historical"]
        if (
            type(stored) is not int
            or stored < 0
            or (
                historical is not None
                and (type(historical) is not int or not 0 <= historical <= stored)
            )
        ):
            raise ValueError(f"invalid edge counts for {name}")
    if any(type(count) is not int or count < 0 for count in staging.values()):
        raise ValueError("invalid staging counts")
    if edge_rows is not None:
        counts = Counter(row["edge_type"] for row in edge_rows)
        if counts != Counter({name: value["stored"] for name, value in edges.items()}):
            raise ValueError("stored edge counts disagree with the supplied rows")
        if all("source_lifecycle" in row and "target_lifecycle" in row for row in edge_rows):
            terminal = _terminal_states(snapshot["config"])
            historical = Counter(
                row["edge_type"] for row in edge_rows if _terminal_end(row, terminal)
            )
            if any(counts["historical"] != historical[name] for name, counts in edges.items()):
                raise ValueError(
                    "historical edge counts disagree with the supplied endpoint states"
                )
    if staging_rows is not None:
        if Counter(row["edge_type"] for row in staging_rows) != Counter(staging):
            raise ValueError("staging counts disagree with the supplied rows")
    return {
        "edges": edges,
        "staging": staging,
        "edge_rows": edge_rows,
        "staging_rows": staging_rows,
    }


def _declaration(name: str) -> dict:
    return {
        "name": name,
        "origin": "auxiliary",
        "description": _AUXILIARY[name],
        "resolution_policy": "transitive_both",
        "write_available": True,
    }


def preview(snapshot: dict) -> dict:
    """Return inventory, conflicts and proposed declarations without writing."""
    identity = _identity(snapshot)
    config = snapshot.get("config") or {}
    graph = _graph_evidence(snapshot)
    callers = snapshot.get("callers", {})
    declared = _assignments(config)
    assignments = declared or []
    transitions = config.get("lifecycle", {}).get("transitions", [])
    existing = snapshot.get("declarations")
    by_name = {}
    conflicts = set()
    for entry in existing or []:
        name = entry["name"]
        if name in by_name:
            conflicts.add(name)
        by_name[name] = entry
    names = (
        set(_AUXILIARY)
        | _RESERVED
        | set(graph["edges"])
        | set(graph["staging"])
        | set(callers)
        | set(by_name)
        | {assignment["edge_type"] for assignment in assignments}
        | {row["creates_edge"] for row in transitions if row.get("creates_edge")}
    )
    additions = []
    required = []
    unresolved = []
    inventory = {}
    coverage = snapshot.get("coverage", {})
    legacy_filename = snapshot.get("legacy_filename_code_match") is True
    for name in sorted(names):
        counts = graph["edges"].get(name, {})
        staged = graph["staging"].get(name, 0)
        inferred = [assignment for assignment in assignments if assignment["edge_type"] == name]
        lifecycle = [row for row in transitions if row.get("creates_edge") == name]
        known_callers = list(callers.get(name, []))
        if name == "covers" and legacy_filename:
            known_callers.append("legacy workflow-to-content filename_code_match")
        implicated = bool(counts.get("stored") or staged or inferred or lifecycle or known_callers)
        inventory[name] = {
            "stored": counts.get("stored", 0) if coverage.get("stored") else counts.get("stored"),
            "historical": counts.get("historical", 0)
            if coverage.get("historical")
            else counts.get("historical"),
            "staged": staged if coverage.get("staging") or name in graph["staging"] else None,
            "inference_assignments": inferred,
            "lifecycle_transitions": lifecycle,
            "callers": known_callers,
        }
        if not implicated:
            continue
        if name in _RESERVED:
            unresolved.append(name)
        if name in _AUXILIARY:
            required.append(name)
            proposed = _declaration(name)
            current = by_name.get(name)
            if current is None:
                additions.append(proposed)
            elif (
                any(
                    not _same_json(current.get(key), proposed[key])
                    for key in ("origin", "resolution_policy", "write_available")
                )
                or not isinstance(current.get("description"), str)
                or not current["description"].strip()
            ):
                conflicts.add(name)

    missing_coverage = {field for field in _COVERAGE if coverage.get(field) is not True}
    if declared is None:
        missing_coverage.add("configuration")
    for claim, evidence_field in (
        ("configuration", "config"),
        ("stored", "edges"),
        ("staging", "staging"),
        ("callers", "callers"),
    ):
        if not isinstance(snapshot.get(evidence_field), dict):
            missing_coverage.add(claim)
    if graph["edge_rows"] is None or graph["staging_rows"] is None:
        missing_coverage.add("row_readback")
    if any(counts["historical"] is None for counts in graph["edges"].values()):
        missing_coverage.add("historical")

    # Explicit tiers are authoritative. Preserve each implicit legacy method
    # only when no assignment already owns that type or method.
    rules = []
    vocabulary = InferenceVocabulary()
    for assignment in assignments:
        name = assignment["edge_type"]
        tier = inference_tier(assignment.get("tier"))
        if tier is None:
            conflicts.add(name)
            continue
        if name in _RESERVED or tier == 3:
            continue
        for rule in assignment.get("inference_rules", []):
            method = rule["method"]
            if method not in ("version_chain", "filename_code_match", "identifier_mention"):
                continue
            if name not in EdgeType or inference_rule_issue(method, EdgeType(name), vocabulary):
                conflicts.add(name)
            entry = by_name.get(name)
            if entry and entry.get("write_available") is not True:
                conflicts.add(name)
    for name in {a["edge_type"] for a in assignments}:
        tiers = {inference_tier(a.get("tier")) for a in assignments if a["edge_type"] == name}
        if len(tiers) > 1:
            conflicts.add(name)
    for name, method, tier in (
        ("supersedes", "version_chain", 1),
        ("covers", "filename_code_match", 2),
    ):
        assigned = [a for a in assignments if a["edge_type"] == name]
        owners = [
            a
            for a in assignments
            if any(rule.get("method") == method for rule in a.get("inference_rules", []))
        ]
        for owner in owners:
            if any(
                rule.keys() - {"method"}
                for rule in owner.get("inference_rules", [])
                if rule["method"] == method
            ):
                conflicts.add(owner["edge_type"])

        if name == "covers" and not legacy_filename:
            continue
        if not assigned and not owners:
            rules.append({"edge_type": name, "tier": tier, "inference_rules": [{"method": method}]})
        elif name == "covers" and not any(
            a in owners and inference_tier(a.get("tier")) == tier for a in assigned
        ):
            conflicts.add(name)
        elif (
            name == "supersedes"
            and not any(a in owners for a in assigned)
            and any(inference_tier(a.get("tier")) in (1, 2) for a in assigned)
        ):
            # The built-in rule runs today and would stop with a registry.
            conflicts.add(name)

    # Freeze the evidence separately from the declarations that can change.
    # Endpoint lifecycle state is part of database captures and receives the
    # same byte-check as each stored edge and candidate.
    evidence = {
        "config": config,
        "graph": graph,
        "coverage": coverage,
        "callers": callers,
        "legacy_filename_code_match": legacy_filename,
        "copy_binding": snapshot.get("copy_binding"),
    }
    return {
        **identity,
        "inventory": inventory,
        "required_declarations": required,
        "declarations_before": existing,
        "declarations_after": (existing or []) + additions if additions else existing,
        "append_inference_assignments": rules,
        "conflicts": sorted(conflicts),
        "unresolved": unresolved,
        "missing_coverage": sorted(missing_coverage),
        "evidence_sha256": _digest(evidence),
        "graph_sha256": _digest(graph),
    }


def _sets(vault: dict, plan: dict, *, rollback: bool = False) -> dict:
    updated = copy.deepcopy(vault)
    key = "declarations_before" if rollback else "declarations_after"
    if plan[key] is None:
        updated.pop("declarations", None)
    else:
        updated["declarations"] = copy.deepcopy(plan[key])
    rules = plan["append_inference_assignments"]
    if rules:
        assignments = updated["config"]["edge_inference"]["tier_assignments"]
        if rollback:
            if not _same_json(assignments[-len(rules) :], rules):
                raise ValueError("configuration conflict: expected appended assignments")
            del assignments[-len(rules) :]
        else:
            assignments.extend(copy.deepcopy(rules))
    return updated


def apply_plan(snapshot: dict, plan: dict, *, rollback: bool = False) -> dict:
    """Check the plan and apply it to a copy of the snapshot; never touch storage."""
    if _identity(snapshot) != {key: plan[key] for key in _identity(snapshot)}:
        raise ValueError("migration plan belongs to another deployment or vault")
    for key in ("conflicts", "unresolved", "missing_coverage"):
        if plan[key]:
            raise ValueError(f"{key}: {', '.join(plan[key])}")

    current = snapshot.get("declarations")
    if not any(
        _same_json(current, plan[key]) for key in ("declarations_before", "declarations_after")
    ):
        raise ValueError("declaration conflict: create a fresh preview")
    rules = plan["append_inference_assignments"]
    assignments = _assignments(snapshot["config"])
    if assignments is None:
        raise ValueError("configuration conflict: missing tier_assignments list")
    baseline = (
        _sets(snapshot, plan, rollback=True)
        if not rules or _same_json(assignments[-len(rules) :], rules)
        else snapshot
    )
    if baseline is snapshot and not _same_json(current, plan["declarations_before"]):
        raise ValueError("declaration conflict: expected inference assignments are missing")
    refreshed = preview(baseline)
    if refreshed["evidence_sha256"] != plan["evidence_sha256"]:
        raise ValueError("inventory evidence changed: create a fresh preview")
    if not _same_json(refreshed, plan):
        raise ValueError("plan conflict: preview no longer matches")
    intended = _sets(baseline, plan)
    if not _same_json(snapshot, baseline) and not _same_json(snapshot, intended):
        raise ValueError("configuration conflict: expected the full before or after configuration")
    return baseline if rollback else intended


def verify_readback(snapshot: dict, plan: dict) -> dict:
    if not _same_json(apply_plan(snapshot, plan), snapshot):
        raise ValueError(
            "readback does not contain the planned vocabulary and inference configuration"
        )
    return {
        "deployment": snapshot["deployment"],
        "vault_id": snapshot["vault_id"],
        "rows_preserved": True,
        "graph_sha256": plan["graph_sha256"],
        "inventory": plan["inventory"],
    }


def capture(snapshot: dict, *, dsn: str, schema: str) -> dict:
    """Capture full rows from the explicitly bound isolated copy."""
    identity = _identity(snapshot)
    binding = snapshot.get("copy_binding", {})
    if (
        any(binding.get(key) != value for key, value in identity.items())
        or binding.get("scope") != "isolated_copy"
        or binding.get("schema") != schema
        or not binding.get("database")
    ):
        raise ValueError(
            "capture requires an explicit isolated copy binding for this vault and schema"
        )
    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        cur.execute("SELECT current_database()")
        if cur.fetchone()[0] != binding["database"]:
            raise ValueError("connection database does not match the isolated copy binding")
        cur.execute(
            sql.SQL("""SELECT to_jsonb(e) || jsonb_build_object(
                        'source_lifecycle', s.lifecycle_status, 'source_doc_type', s.doc_type,
                        'target_lifecycle', t.lifecycle_status, 'target_doc_type', t.doc_type)
                       FROM {schema}.edges e
                       LEFT JOIN {schema}.documents s ON s.id = e.source_id
                       LEFT JOIN {schema}.documents t ON t.id = e.target_id
                       ORDER BY e.id""").format(schema=sql.Identifier(schema))
        )
        edges = [row[0] for row in cur]
        cur.execute(
            sql.SQL("SELECT to_jsonb(s) FROM {}.staging_edges s ORDER BY s.id").format(
                sql.Identifier(schema)
            )
        )
        staging = [row[0] for row in cur]
    terminal_states = _terminal_states(snapshot["config"])
    counts = Counter(edge["edge_type"] for edge in edges)
    historical = Counter(
        edge["edge_type"] for edge in edges if _terminal_end(edge, terminal_states)
    )
    result = copy.deepcopy(snapshot)
    result.update(
        {
            "edges": {
                name: {"stored": count, "historical": historical[name]}
                for name, count in counts.items()
            },
            "staging": dict(Counter(edge["edge_type"] for edge in staging)),
            "edge_rows": edges,
            "staging_rows": staging,
        }
    )
    result.setdefault("coverage", {}).update(
        stored=True,
        historical=result.get("coverage", {}).get("configuration") is True,
        staging=True,
        row_readback=True,
    )
    return result


def _read(path: Path) -> dict:
    return json.loads(path.read_text())


def _write(value: dict, path: Path | None) -> None:
    encoded = json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    if path is None:
        print(encoded, end="")
        return
    with tempfile.NamedTemporaryFile(
        dir=path.parent, prefix=f".{path.name}.", mode="w", encoding="utf-8", delete=False
    ) as tmp:
        name = Path(tmp.name)
        try:
            tmp.write(encoded)
            tmp.close()
            # Place the completed file only if the destination is new.
            os.link(name, path)
        finally:
            name.unlink()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    for action in ("capture", "preview", "apply", "verify", "rollback"):
        command = commands.add_parser(action)
        command.add_argument("snapshot", type=Path)
        command.add_argument("--output", type=Path)
        if action in {"apply", "verify", "rollback"}:
            command.add_argument("plan", type=Path)
        if action == "capture":
            command.add_argument("--schema", required=True)
    args = parser.parse_args(argv)
    try:
        snapshot = _read(args.snapshot)
        match args.action:
            case "capture":
                result = capture(
                    snapshot, dsn=os.environ["SAGE_MIGRATION_READ_DSN"], schema=args.schema
                )
            case "preview":
                result = preview(snapshot)
            case "verify":
                result = verify_readback(snapshot, _read(args.plan))
            case "apply" | "rollback":
                result = apply_plan(snapshot, _read(args.plan), rollback=args.action == "rollback")
        _write(result, args.output)
    except (KeyError, OSError, TypeError, ValueError, psycopg.Error) as exc:
        print(f"Edge vocabulary {args.action} refused: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

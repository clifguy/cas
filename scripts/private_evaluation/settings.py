"""Explicit settings, approved queries, and the approval that covers both."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sage.storage.postgres.schema import refuse_reserved_schema

from .custody import digest, encode
from .refusals import Reason, Refused

_FIELDS = {
    "format",
    "owner",
    "deployment",
    "source",
    "vault",
    "lifecycle_states",
    "population",
    "experiment",
    "parameters",
    "model",
    "postgres_bin",
}
_SOURCE_FIELDS = {"host", "port", "user", "database", "sslmode"}
_APPROVAL_FIELDS = {"approved_by", "approved_at", "settings_sha256", "queries_sha256"}
_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}
# The client library expands a database name holding "=" or a URL into a whole
# connection, so names are limited to characters that cannot carry one.
_HOST = re.compile(r"[A-Za-z0-9_.:-]+|/[A-Za-z0-9_./ -]+")
_NAME = re.compile(r"[A-Za-z0-9_@.-]+")


@dataclass(frozen=True)
class Source:
    host: str
    port: int
    user: str
    database: str
    sslmode: str

    def connection_arguments(self, password: str | None) -> dict[str, Any]:
        """Every coordinate spelled out, leaving nothing to client defaults."""
        arguments: dict[str, Any] = {
            "host": self.host,
            "port": self.port,
            "user": self.user,
            "dbname": self.database,
            "sslmode": self.sslmode,
            "passfile": "/dev/null",
            "connect_timeout": 10,
            "application_name": "private-evaluation",
            # row_security=off turns silently hidden rows into an error.
            "options": "-c default_transaction_read_only=on -c row_security=off",
        }
        if self.sslmode == "verify-full":
            arguments["sslrootcert"] = "system"
        if password is not None:
            arguments["password"] = password
        return arguments


@dataclass(frozen=True)
class Model:
    name: str
    revision: str


@dataclass(frozen=True)
class Settings:
    owner: str
    deployment: str
    source: Source
    vault: str
    lifecycle_states: tuple[str, ...]
    #: Chosen document ids, or ``None`` when the settings say ``"all"``.
    population: tuple[str, ...] | None
    experiment: str
    parameters: dict[str, Any]
    model: Model | None
    postgres_bin: Path


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    found = dict(pairs)
    if len(found) != len(pairs):
        raise ValueError("duplicate key")
    return found


def _no_constant(name: str) -> None:
    raise ValueError(name)


def strict_json(raw: bytes) -> dict[str, Any]:
    """Parse an object, refusing duplicate keys and non-finite numbers."""
    try:
        value = json.loads(
            raw.decode("utf-8"), object_pairs_hook=_unique, parse_constant=_no_constant
        )
    except ValueError as exc:
        raise Refused(Reason.JSON) from exc
    if not isinstance(value, dict):
        raise Refused(Reason.JSON)
    return value


def _text(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _names(value: object) -> bool:
    return (
        isinstance(value, list)
        and bool(value)
        and all(_text(v) for v in value)
        and len(set(value)) == len(value)
    )


def _source(value: object) -> Source:
    if not isinstance(value, dict) or set(value) != _SOURCE_FIELDS:
        raise Refused(Reason.SETTINGS_FIELDS)
    host, port, sslmode = value["host"], value["port"], value["sslmode"]
    local = host in _LOCAL_HOSTS or (isinstance(host, str) and host.startswith("/"))
    modes = ("disable", "require", "verify-full") if local else ("require", "verify-full")
    if (
        not isinstance(host, str)
        or not _HOST.fullmatch(host)
        or type(port) is not int
        or not 1 <= port <= 65535
        or not all(
            isinstance(value[k], str) and _NAME.fullmatch(value[k]) for k in ("user", "database")
        )
        or sslmode not in modes
    ):
        raise Refused(Reason.SOURCE_CONNECTION)
    return Source(host, port, value["user"], value["database"], sslmode)


def parse_settings(raw: bytes) -> Settings:
    value = strict_json(raw)
    if set(value) != _FIELDS:
        raise Refused(Reason.SETTINGS_FIELDS)
    source = _source(value["source"])
    try:
        refuse_reserved_schema(value["vault"])
    except ValueError as exc:
        raise Refused(Reason.VAULT_NAME) from exc
    model, population, folder = value["model"], value["population"], value["postgres_bin"]
    if (
        type(value["format"]) is not int
        or value["format"] != 1
        or not all(_text(value[k]) for k in ("owner", "deployment", "experiment"))
        or not _names(value["lifecycle_states"])
        or not (population == "all" or _names(population))
        or not isinstance(value["parameters"], dict)
        or not _text(folder)
        or not Path(folder).is_absolute()
        or not (
            model is None
            or (
                isinstance(model, dict)
                and set(model) == {"name", "revision"}
                and all(_text(v) for v in model.values())
            )
        )
    ):
        raise Refused(Reason.SETTINGS_VALUE)
    return Settings(
        owner=value["owner"],
        deployment=value["deployment"],
        source=source,
        vault=value["vault"],
        lifecycle_states=tuple(value["lifecycle_states"]),
        population=None if population == "all" else tuple(population),
        experiment=value["experiment"],
        parameters=value["parameters"],
        model=None if model is None else Model(**model),
        postgres_bin=Path(folder),
    )


def parse_queries(raw: bytes) -> list[dict[str, Any]]:
    """Require ids that stay distinct once they become JSON keys."""
    value = strict_json(raw)
    rows = value.get("queries")
    if (
        set(value) != {"queries"}
        or not isinstance(rows, list)
        or not rows
        or not all(isinstance(row, dict) and _text(row.get("id")) for row in rows)
        or len({row["id"] for row in rows}) != len(rows)
    ):
        raise Refused(Reason.QUERIES)
    return rows


def new_approval(reviewer: str, settings: bytes, queries: bytes, now: datetime) -> bytes:
    if not _text(reviewer):
        raise Refused(Reason.APPROVAL_REVIEWER)
    return encode(
        {
            "approved_by": reviewer,
            "approved_at": now.astimezone(UTC).isoformat(),
            "settings_sha256": digest(settings),
            "queries_sha256": digest(queries),
        }
    )


def check_signature(record: Mapping[str, Any], who: str, when: str, now: datetime) -> None:
    """Check a named person and a UTC time that has already passed."""
    if not _text(record[who]):
        raise Refused(Reason.APPROVAL_REVIEWER)
    try:
        moment = datetime.fromisoformat(record[when])
    except (TypeError, ValueError) as exc:
        raise Refused(Reason.APPROVAL_TIME) from exc
    if moment.utcoffset() != timedelta(0):
        raise Refused(Reason.APPROVAL_TIMEZONE)
    if moment > now:
        raise Refused(Reason.APPROVAL_FUTURE)


def check_approval(raw: bytes, settings: bytes, queries: bytes, now: datetime) -> None:
    record = strict_json(raw)
    if set(record) != _APPROVAL_FIELDS:
        raise Refused(Reason.APPROVAL_FIELDS)
    check_signature(record, "approved_by", "approved_at", now)
    if (record["settings_sha256"], record["queries_sha256"]) != (
        digest(settings),
        digest(queries),
    ):
        raise Refused(Reason.APPROVAL_STALE)

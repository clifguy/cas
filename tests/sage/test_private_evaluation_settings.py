"""Settings, approvals and queries are explicit, typed and refused separately."""

from __future__ import annotations

import copy
import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from scripts.private_evaluation import settings as parsing
from scripts.private_evaluation.refusals import Reason, Refused
from tests.helpers.private_evaluation import queries, settings

NOW = datetime(2026, 6, 1, 12, tzinfo=UTC)


def encode(value: object) -> bytes:
    return json.dumps(value).encode()


def refusal(call: Callable[[], object]) -> Reason:
    with pytest.raises(Refused) as caught:
        call()
    return caught.value.reason


def test_complete_settings_are_accepted() -> None:
    parsed = parsing.parse_settings(encode(settings()))
    assert (parsed.vault, parsed.lifecycle_states, parsed.population) == (
        "sample_vault",
        ("current",),
        None,
    )
    assert parsed.source.host == "localhost" and parsed.source.port == 5432
    chosen = parsing.parse_settings(encode(settings(population=["00000001_alpha"])))
    assert chosen.population == ("00000001_alpha",)


@pytest.mark.parametrize("field", sorted(settings()))
def test_every_setting_is_required(field: str) -> None:
    value = settings()
    del value[field]
    assert refusal(lambda: parsing.parse_settings(encode(value))) is Reason.SETTINGS_FIELDS


@pytest.mark.parametrize("field", sorted(settings()["source"]))
def test_every_source_coordinate_is_required(field: str) -> None:
    value = settings()
    del value["source"][field]
    assert refusal(lambda: parsing.parse_settings(encode(value))) is Reason.SETTINGS_FIELDS


@pytest.mark.parametrize("extra", ["scratch", "output", "password"])
def test_unknown_settings_are_refused(extra: str) -> None:
    assert (
        refusal(lambda: parsing.parse_settings(encode(settings(**{extra: "x"}))))
        is Reason.SETTINGS_FIELDS
    )
    value = settings()
    value["source"][extra] = "x"
    assert refusal(lambda: parsing.parse_settings(encode(value))) is Reason.SETTINGS_FIELDS


@pytest.mark.parametrize(
    ("field", "bad", "reason"),
    [
        ("format", 2, Reason.SETTINGS_VALUE),
        ("format", True, Reason.SETTINGS_VALUE),
        ("vault", "", Reason.VAULT_NAME),
        ("vault", "public", Reason.VAULT_NAME),
        ("vault", "pg_catalog", Reason.VAULT_NAME),
        ("vault", 'x"; DROP', Reason.VAULT_NAME),
        ("lifecycle_states", [], Reason.SETTINGS_VALUE),
        ("lifecycle_states", "current", Reason.SETTINGS_VALUE),
        ("lifecycle_states", ["current", "current"], Reason.SETTINGS_VALUE),
        ("population", [], Reason.SETTINGS_VALUE),
        ("population", "some", Reason.SETTINGS_VALUE),
        ("population", None, Reason.SETTINGS_VALUE),
        ("population", ["a", 1], Reason.SETTINGS_VALUE),
        ("experiment", " ", Reason.SETTINGS_VALUE),
        ("parameters", None, Reason.SETTINGS_VALUE),
        ("model", {"name": "m"}, Reason.SETTINGS_VALUE),
        ("model", {"name": "m", "revision": ""}, Reason.SETTINGS_VALUE),
        ("postgres_bin", "bin", Reason.SETTINGS_VALUE),
    ],
)
def test_invalid_setting_is_refused(field: str, bad: object, reason: Reason) -> None:
    assert refusal(lambda: parsing.parse_settings(encode(settings(**{field: bad})))) is reason


@pytest.mark.parametrize(
    ("field", "bad"),
    [
        ("host", ""),
        ("host", "one,two"),
        ("host", "relative/socket"),
        ("host", "host=other"),
        ("host", ["localhost"]),
        ("host", {}),
        ("host", 1),
        ("port", 0),
        ("port", 65536),
        ("port", "5432"),
        ("port", True),
        ("user", " "),
        ("database", ""),
        ("database", "service=implicit"),
        ("database", "postgresql://elsewhere/x"),
        ("sslmode", "prefer"),
    ],
)
def test_source_never_falls_back_to_client_defaults(field: str, bad: object) -> None:
    value = settings()
    # Encrypted, so that the rule for remote hosts cannot refuse a bad name first.
    value["source"]["sslmode"] = "verify-full"
    parsing.parse_settings(encode(value))
    value["source"][field] = bad
    assert refusal(lambda: parsing.parse_settings(encode(value))) is Reason.SOURCE_CONNECTION


def test_remote_source_requires_encryption() -> None:
    value = settings()
    value["source"]["host"] = "db.invalid"
    assert refusal(lambda: parsing.parse_settings(encode(value))) is Reason.SOURCE_CONNECTION
    value["source"]["sslmode"] = "verify-full"
    source = parsing.parse_settings(encode(value)).source
    assert source.host == "db.invalid"
    # Without this the client looks for a certificate file in the home directory.
    assert source.connection_arguments(None)["sslrootcert"] == "system"


def test_connection_arguments_are_complete_and_ignore_password_files() -> None:
    source = parsing.parse_settings(encode(settings())).source
    arguments = source.connection_arguments("secret")
    assert {k: arguments[k] for k in ("host", "port", "user", "dbname", "password")} == {
        "host": "localhost",
        "port": 5432,
        "user": "reader",
        "dbname": "sample",
        "password": "secret",
    }
    assert arguments["passfile"] == "/dev/null"
    assert arguments["connect_timeout"] == 10
    assert "sslrootcert" not in arguments
    assert "password" not in source.connection_arguments(None)


@pytest.mark.parametrize("raw", [b"{", b"\xff", b"[]", b'{"a": NaN}', b'{"a": 1, "a": 1}'])
def test_ambiguous_json_is_refused(raw: bytes) -> None:
    assert refusal(lambda: parsing.strict_json(raw)) is Reason.JSON


def test_query_identifiers_survive_as_keys() -> None:
    rows = parsing.parse_queries(encode(queries({"id": "1"}, {"id": "2"})))
    assert [row["id"] for row in rows] == ["1", "2"]


@pytest.mark.parametrize(
    "rows",
    [
        [{"id": 1}, {"id": "1"}],
        [{"id": "1"}, {"id": "1"}],
        [{"id": ""}],
        [{"id": " "}],
        [{"id": True}],
        [{"text": "x"}],
        ["x"],
    ],
)
def test_colliding_or_untyped_query_ids_are_refused(rows: list[Any]) -> None:
    assert refusal(lambda: parsing.parse_queries(encode({"queries": rows}))) is Reason.QUERIES


def test_empty_or_unexpected_query_file_is_refused() -> None:
    for value in ({"queries": []}, {"queries": [{"id": "a"}], "more": 1}, {}):
        assert refusal(lambda value=value: parsing.parse_queries(encode(value))) is Reason.QUERIES


@pytest.fixture
def approved() -> tuple[bytes, bytes, dict[str, Any]]:
    config, rows = encode(settings()), encode(queries())
    return config, rows, json.loads(parsing.new_approval("Reviewer", config, rows, NOW))


def check(approved: tuple[bytes, bytes, dict[str, Any]], **changes: Any) -> None:
    config, rows, record = approved
    record = copy.deepcopy(record)
    record.update(changes)
    parsing.check_approval(encode(record), config, rows, NOW)


def test_current_approval_is_accepted(approved: tuple) -> None:
    check(approved)
    check(approved, approved_at="2026-06-01T11:59:59Z")


@pytest.mark.parametrize(
    ("moment", "reason"),
    [
        ("not a time", Reason.APPROVAL_TIME),
        ("2026-06-01T11:00:00", Reason.APPROVAL_TIMEZONE),
        ("2026-06-01T11:00:00+01:00", Reason.APPROVAL_TIMEZONE),
        ((NOW + timedelta(days=1)).isoformat(), Reason.APPROVAL_FUTURE),
        (7, Reason.APPROVAL_TIME),
    ],
)
def test_approval_time_faults_are_distinct(approved: tuple, moment: object, reason: Reason) -> None:
    assert refusal(lambda: check(approved, approved_at=moment)) is reason


@pytest.mark.parametrize("name", ["", " ", None, 3])
def test_approval_names_a_reviewer(approved: tuple, name: object) -> None:
    assert refusal(lambda: check(approved, approved_by=name)) is Reason.APPROVAL_REVIEWER


def test_approval_is_not_created_without_a_reviewer() -> None:
    assert refusal(lambda: parsing.new_approval(" ", b"", b"", NOW)) is Reason.APPROVAL_REVIEWER


def test_approval_covers_both_exact_files(approved: tuple) -> None:
    config, rows, record = approved
    for changed in ((config + b"\n", rows), (config, rows + b"\n")):
        assert (
            refusal(lambda changed=changed: parsing.check_approval(encode(record), *changed, NOW))
            is Reason.APPROVAL_STALE
        )


def test_approval_has_no_missing_or_extra_fields(approved: tuple) -> None:
    config, rows, record = approved
    for field in record:
        partial = {k: v for k, v in record.items() if k != field}
        assert (
            refusal(
                lambda partial=partial: parsing.check_approval(encode(partial), config, rows, NOW)
            )
            is Reason.APPROVAL_FIELDS
        )
    assert refusal(lambda: check(approved, note="x")) is Reason.APPROVAL_FIELDS

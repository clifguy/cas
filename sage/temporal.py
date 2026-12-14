"""The one grammar for declared ``date`` and ``date-time`` values (CAS-ADR-028).

A typed-metadata field may declare ``format: date`` or ``format: date-time``.
This module decides which strings satisfy each, for stored values and filter
operands alike. It depends only on the standard library: a check borrowed from
an optional format package silently passes everything where that package is not
installed.

``date`` is a full RFC 3339 calendar date. ``date-time`` is an RFC 3339
date-time, which always carries a timezone. Days the calendar lacks, year
0000, hour 24 and leap seconds are refused, so every admitted value names a
moment that Postgres can compare. The patterns are written in the syntax
Python and Postgres share, so the storage layer guards its own parsing with
them.
"""

from __future__ import annotations

import re
from datetime import date
from typing import Literal

import jsonschema

TemporalFormat = Literal["date", "date-time"]

#: Fractional-second digits admitted. Postgres bounds a regular-expression
#: repetition at this count, and both engines must admit the same strings.
MAX_FRACTION_DIGITS = 255

_DATE = "[0-9]{4}-[0-9]{2}-[0-9]{2}"
_CLOCK = "([01][0-9]|2[0-3]):[0-5][0-9]"

#: Unanchored syntax per format; a match is a value once its day exists.
PATTERNS: dict[str, str] = {
    "date": _DATE,
    "date-time": (
        f"{_DATE}[Tt]{_CLOCK}:[0-5][0-9]([.][0-9]{{1,{MAX_FRACTION_DIGITS}}})?([Zz]|[+-]{_CLOCK})"
    ),
}

#: What each format requires, in the words a refusal uses.
EXPECTATIONS: dict[str, str] = {
    "date": "a full RFC 3339 calendar date, such as 2026-02-28",
    "date-time": "an RFC 3339 date-time with a timezone, such as 2026-02-28T21:02:15Z",
}

_COMPILED = {fmt: re.compile(pattern) for fmt, pattern in PATTERNS.items()}


def conforms(fmt: TemporalFormat, value: str) -> bool:
    """Whether ``value`` is a well-formed ``fmt`` value naming a real moment."""
    if _COMPILED[fmt].fullmatch(value) is None:
        return False
    try:
        date.fromisoformat(value[:10])
    except ValueError:
        return False
    return True


#: Enforces the two temporal formats and leaves every other declared format
#: an annotation.
FORMAT_CHECKER = jsonschema.FormatChecker(formats=())


@FORMAT_CHECKER.checks("date")
def _check_date(instance: object) -> bool:
    return not isinstance(instance, str) or conforms("date", instance)


@FORMAT_CHECKER.checks("date-time")
def _check_date_time(instance: object) -> bool:
    return not isinstance(instance, str) or conforms("date-time", instance)


def _temporal_formats(error: jsonschema.ValidationError) -> list[str]:
    """The temporal formats this error, or a union branch beneath it, failed."""
    if error.validator == "format" and error.validator_value in EXPECTATIONS:
        return [error.validator_value]
    return [fmt for branch in error.context or () for fmt in _temporal_formats(branch)]


def describe_violation(error: jsonschema.ValidationError) -> str:
    """The schema error's message, saying what any failed temporal format requires."""
    formats = dict.fromkeys(_temporal_formats(error))
    if not formats:
        return error.message
    return f"{error.message} (expected {' or '.join(EXPECTATIONS[fmt] for fmt in formats)})"

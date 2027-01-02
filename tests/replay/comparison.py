"""Compare an answer with its recording: placeholders, outcomes and differences."""

from __future__ import annotations

import copy
import json
import re
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final

import yaml

HERE: Final = Path(__file__).resolve().parent
NUMBER_MARKS: Final[dict[str, type]] = {"<integer>": int, "<number>": float}
_LAST_EXPIRY: Final = timedelta(days=1)


class UnreadableAnswer(Exception):
    """An answer holds something the check does not know how to compare."""


@dataclass(frozen=True)
class Rules:
    """The contents of ``placeholders.yaml``."""

    patterns: tuple[tuple[str, re.Pattern[str]], ...]
    #: Field name to the kind of its value and the form that value must have.
    fields: Mapping[str, tuple[str, re.Pattern[str]]]
    ignored_headers: frozenset[str]
    future_times: frozenset[str]
    varying_numbers: tuple[dict[str, str], ...]
    unordered: tuple[dict[str, str], ...]
    kinds: Mapping[str, dict[str, Any]]

    @property
    def mark(self) -> re.Pattern[str]:
        """Matches one placeholder."""
        return re.compile(rf"<({'|'.join(self.kinds)}) ([^<>]+)>")

    def unordered_paths(self, operation: str) -> frozenset[str]:
        """The lists of ``operation`` whose order is not compared."""
        return frozenset(e["path"] for e in self.unordered if e["operation"] == operation)

    def number_paths(self, operation: str) -> frozenset[str]:
        """The numbers of ``operation`` that are not compared."""
        return frozenset(e["path"] for e in self.varying_numbers if e["operation"] == operation)


def read_rules(data: Mapping[str, Any]) -> Rules:
    """Build the rules from the parsed file, refusing anything not understood."""
    expected = {"kinds", "future_times", "ignored_headers", "varying_numbers", "unordered"}
    if set(data) != expected:
        raise ValueError(f"placeholders.yaml must have exactly {sorted(expected)}")
    patterns: list[tuple[str, re.Pattern[str]]] = []
    fields: dict[str, tuple[str, re.Pattern[str]]] = {}
    for kind, rule in data["kinds"].items():
        if unknown := set(rule) - {"replaces", "patterns", "fields", "example", "near_miss"}:
            raise ValueError(f"kind {kind} has unknown keys {sorted(unknown)}")
        patterns += [(kind, re.compile(p)) for p in rule["patterns"]]
        fields |= {n: (kind, re.compile(form)) for n, form in rule.get("fields", {}).items()}
    for name in ("varying_numbers", "unordered"):
        for entry in data[name]:
            if set(entry) != {"operation", "path", "reason"} or not all(entry.values()):
                raise ValueError(f"{name} entry needs operation, path and reason: {entry}")
            if "*" in entry["operation"] + entry["path"]:
                raise ValueError(f"{name} entry has a wildcard: {entry}")
    return Rules(
        patterns=tuple(patterns),
        fields=fields,
        future_times=frozenset(data["future_times"]),
        ignored_headers=frozenset(data["ignored_headers"]),
        varying_numbers=tuple(data["varying_numbers"]),
        unordered=tuple(data["unordered"]),
        kinds=data["kinds"],
    )


RULES: Final[Rules] = read_rules(yaml.safe_load((HERE / "placeholders.yaml").read_text()))


@dataclass(frozen=True)
class Finding:
    """One difference. ``call`` is filled in by the caller that knows it."""

    path: str
    message: str
    recorded: Any = None
    found: Any = None
    call: str = ""
    #: The value found, as the server sent it. Never shown, because it is the run's own.
    value: Any = field(default=None, repr=False, compare=False)

    def __str__(self) -> str:
        shown = f"{self.call} {self.path}: {self.message}"
        if self.recorded is None and self.found is None:
            return shown
        return f"{shown} (recorded {self.recorded!r}, found {self.found!r})"


def instant(text: str) -> datetime:
    """Parse the replaced part of a time, which is always UTC here."""
    return datetime.fromisoformat(text).replace(tzinfo=UTC)


def utc_now() -> datetime:
    """The current time; replaced in tests."""
    return datetime.now(UTC)


@dataclass
class Names:
    """What every placeholder of one run stands for, one to one."""

    started: datetime
    clock: Callable[[], datetime] = utc_now
    rules: Rules = RULES
    by_name: dict[str, str] = field(default_factory=dict)
    by_value: dict[str, str] = field(default_factory=dict)
    #: Values that come from the source files or a request, not from the server.
    given: set[str] = field(default_factory=set)
    _whole: list[tuple[str, str]] = field(default_factory=list)
    #: Field name to the placeholder and value it may hold.
    _in_field: dict[str, tuple[str, str]] = field(default_factory=dict)
    #: The call being answered. A value first seen in its answer is named after it.
    call: str = ""
    #: Names given while recording this run, and those since changed to a recorded one.
    minted: set[str] = field(default_factory=set)
    renamed: dict[str, str] = field(default_factory=dict)

    def copy(self) -> Names:
        """An independent copy, as the names stand now."""
        return copy.deepcopy(self)

    def bind(self, kind: str, label: str, value: str, *, given: bool = False) -> None:
        """Name ``value`` unless it has a name. The first name wins."""
        if kind not in self.rules.kinds:
            raise ValueError(f"{kind} is not a listed kind")
        if value in self.by_value:
            return
        name = f"<{kind} {label}>"
        if name in self.by_name or not self.rules.mark.fullmatch(name):
            raise ValueError(f"cannot use the name {name}")
        self.by_name[name] = value
        self.by_value[value] = name
        if given:
            self.given.add(value)
        if kind in ("place", "build"):
            self._whole.append((kind, value))
            self._whole.sort(key=lambda known: -len(known[1]))

    def bind_field(self, name: str, label: str, value: str) -> None:
        """Name ``value`` only where it is the whole value of the field ``name``."""
        placeholder = f"<place {label}>"
        self._in_field[name] = (placeholder, value)
        self.by_name[placeholder] = value

    def split(self, text: str, name: str | None = None) -> list[tuple[str | None, str]]:
        """Cut ``text`` into fixed parts (kind ``None``) and values of a replaced kind."""
        if name is not None and text:
            if name in self.rules.fields:
                kind, form = self.rules.fields[name]
                return [(kind if form.fullmatch(text) else None, text)]
            if name in self._in_field and self._in_field[name][1] == text:
                return [("place", text)]
        spots: list[tuple[int, int, str]] = []

        def add(start: int, end: int, kind: str) -> None:
            if all(end <= s or start >= e for s, e, _ in spots):
                spots.append((start, end, kind))

        for kind, value in self._whole:
            # A release number inside a longer number is another number.
            edge = r"[0-9A-Za-z.]" if kind == "build" else r"[0-9A-Za-z_]"
            for m in re.finditer(rf"(?<!{edge}){re.escape(value)}(?!{edge})", text):
                add(*m.span(), kind)
        for kind, pattern in self.rules.patterns:
            for m in pattern.finditer(text):
                add(*m.span(1), kind)
        parts: list[tuple[str | None, str]] = []
        at = 0
        for start, end, kind in sorted(spots):
            if start > at:
                parts.append((None, text[at:start]))
            parts.append((kind, text[start:end]))
            at = end
        if at < len(text):
            parts.append((None, text[at:]))
        return parts

    def _alone(self, name: str | None, value: str) -> bool:
        return name in self._in_field and self._in_field[name][1] == value

    def _name_of(self, kind: str, value: str, name: str | None, *, mint: bool) -> str:
        if self._alone(name, value):
            return self._in_field[name][0]
        if value in self.by_value:
            return self.by_value[value]
        if not mint:
            return f"<{kind}>"
        first = f"new {self.call}".strip()
        n = 1
        while f"<{kind} {first} {n}>" in self.by_name:
            n += 1
        self.bind(kind, f"{first} {n}", value)
        self.minted.add(self.by_value[value])
        return self.by_value[value]

    def _prefer(self, label: str, value: str) -> None:
        """Give a value the name a recording has for it, if its own is from this run.

        A call recorded before a later one may be the first to show a value that the
        later recording names. That recording must not change, so the new one does.
        """
        own = self.by_value.get(value)
        if own in self.minted and label not in self.by_name:
            self.minted.discard(own)
            self.renamed[own] = label
            del self.by_name[own]
            self.by_name[label] = value
            self.by_value[value] = label

    def render(self, value: Any, *, mint: bool = False, name: str | None = None) -> Any:
        """Replace values by placeholders.

        With ``mint``, an unnamed value gets a new name; this is how an answer is
        recorded. Without it, only the kind is shown, so a message never holds a
        value of the run.
        """
        if isinstance(value, dict):
            shown: dict[str, Any] = {}
            for key, item in value.items():
                label = self.render(key, mint=mint)
                while label in shown:
                    label += "'"
                shown[label] = self.render(item, mint=mint, name=key)
            return shown
        if isinstance(value, list):
            return [self.render(item, mint=mint) for item in value]
        if not isinstance(value, str):
            return value
        if self.rules.mark.search(value) or value in NUMBER_MARKS:
            raise UnreadableAnswer(f"the answer already holds placeholder text: {value[:80]!r}")
        return "".join(
            text if kind is None else self._name_of(kind, text, name, mint=mint)
            for kind, text in self.split(value, name)
        )

    def fill(self, value: Any) -> Any:
        """Replace placeholders by the values they stand for."""
        if isinstance(value, dict):
            return {self.fill(k): self.fill(v) for k, v in value.items()}
        if isinstance(value, list):
            return [self.fill(item) for item in value]
        if not isinstance(value, str):
            return value

        def known(m: re.Match[str]) -> str:
            if m[0] not in self.by_name:
                raise ValueError(f"nothing in this run is called {m[0]}")
            return self.by_name[m[0]]

        return self.rules.mark.sub(known, value)

    def within_run(self, text: str, name: str | None = None) -> bool:
        """Whether a time falls between the start of the run and now."""
        last = self.clock()
        if name in self.rules.future_times:
            last += _LAST_EXPIRY
        return self.started <= instant(text) <= last

    def match(self, recorded: str, found: str, name: str | None = None) -> str | None:
        """Match one text. ``None`` if it agrees, otherwise what is wrong.

        A placeholder that names something in the run must meet exactly that
        value. One numbered ``new`` is bound by the first value it meets, and that
        value must not have a name already.
        """
        wanted: list[tuple[str | None, str]] = []
        at = 0
        for m in self.rules.mark.finditer(recorded):
            if m.start() > at:
                wanted.append((None, recorded[at : m.start()]))
            wanted.append((m[1], m[0]))
            at = m.end()
        if at < len(recorded):
            wanted.append((None, recorded[at:]))
        parts = self.split(found, name)
        if [(k, None if k else t) for k, t in wanted] != [(k, None if k else t) for k, t in parts]:
            return "value changed"
        fresh: dict[str, str] = {}
        for (kind, label), (_, value) in zip(wanted, parts, strict=True):
            if kind is None:
                continue
            if label.startswith(f"<{kind} new "):
                self._prefer(label, value)
            if label in self.by_name or value in self.by_value:
                if self.by_name.get(label) != value:
                    return _differs(kind)
            elif label in fresh or value in fresh.values():
                if fresh.get(label) != value:
                    return _differs(kind)
            elif not label.startswith(f"<{kind} new "):
                return f"{kind} is not the stored one"
            elif kind == "time" and not self.within_run(value, name):
                return "time is outside the run"
            else:
                fresh[label] = value
        for label, value in fresh.items():
            self.by_name[label] = value
            self.by_value[value] = label
        return None


def _differs(kind: str) -> str:
    return "id differs" if kind in ("document", "edge") else f"{kind} differs"


def walk(value: Any, at: str = "") -> Iterator[tuple[str, str]]:
    """Every text in a stored value, a request or an answer, object keys included."""
    if isinstance(value, dict):
        for key in sorted(value):
            yield from walk(key, f"{at}/key")
            yield from walk(value[key], f"{at}/{key}")
    elif isinstance(value, list):
        for i, item in enumerate(value):
            yield from walk(item, f"{at}/{i}")
    elif isinstance(value, datetime):
        yield at, value.astimezone(UTC).isoformat()
    elif isinstance(value, str):
        yield at, value


def _text(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False)


def _pair_keys(recorded: dict[str, Any], found: dict[str, Any], names: Names) -> dict[str, str]:
    """Which key of ``found`` stands for each key of ``recorded``."""
    shown = {key: names.render(key) for key in found}
    pairs = {r: key for r in recorded for key, text in shown.items() if text == r}
    for r in recorded:
        if r in pairs or not names.rules.mark.search(r):
            continue
        for key in found:
            if key in pairs.values():
                continue
            trial = names.copy()
            if trial.match(r, key) is None and not compare(recorded[r], found[key], trial):
                names.match(r, key)
                pairs[r] = key
                break
    return pairs


def compare(
    recorded: Any,
    found: Any,
    names: Names,
    *,
    unordered: frozenset[str] = frozenset(),
    at: str = "",
    name: str | None = None,
) -> list[Finding]:
    """Every difference between a recorded body and the one found."""
    out: list[Finding] = []
    if isinstance(recorded, dict) and isinstance(found, dict):
        pairs = _pair_keys(recorded, found, names)
        for key, want in recorded.items():
            path = f"{at}/{key}"
            if key in pairs:
                got = found[pairs[key]]
                out += compare(want, got, names, unordered=unordered, at=path, name=key)
            else:
                out.append(Finding(path, "field missing", want))
        for key in found:
            if key not in pairs.values():
                added = found[key]
                message = (
                    "null where the recording has no field" if added is None else "field added"
                )
                shown = names.render(added, name=key)
                out.append(Finding(f"{at}/{names.render(key)}", message, None, shown, value=added))
        return out
    if isinstance(recorded, list) and isinstance(found, list):
        want_text = [_text(item) for item in recorded]
        found_text = [_text(item) for item in names.render(found)]
        order = range(len(found))
        if at in unordered:
            order = sorted(order, key=lambda i: found_text[i])
            recorded = sorted(recorded, key=_text)
        elif want_text != found_text and sorted(want_text) == sorted(found_text):
            return [Finding(at, "list order changed", want_text, found_text, value=found)]
        got_items = [found[i] for i in order]
        for i in range(max(len(recorded), len(got_items))):
            path = f"{at}/{i}"
            if i >= len(got_items):
                out.append(Finding(path, "item missing", recorded[i]))
            elif i >= len(recorded):
                extra = got_items[i]
                out.append(Finding(path, "item added", None, names.render(extra), value=extra))
            else:
                out += compare(recorded[i], got_items[i], names, unordered=unordered, at=path)
        return out
    if isinstance(recorded, str) and recorded in NUMBER_MARKS:
        if type(found) is NUMBER_MARKS[recorded] and found >= 0:
            return []
        message = "varying number has the wrong type or is negative"
        return [Finding(at, message, recorded, names.render(found), value=found)]
    if isinstance(recorded, str) and isinstance(found, str):
        shown = names.render(found, name=name)
        fault = names.match(recorded, found, name)
        return [] if fault is None else [Finding(at, fault, recorded, shown, value=found)]
    if type(recorded) is type(found) and recorded == found:
        return []
    shown = names.render(found, name=name)
    return [Finding(at, "value changed", recorded, shown, value=found)]


@dataclass(frozen=True)
class Answer:
    """What came back: the HTTP status, or ``ok``/``error`` for MCP, and the body."""

    status: int | str
    body: Any
    #: The response headers, except those ``placeholders.yaml`` lists as ignored.
    headers: Mapping[str, str] = field(default_factory=dict)


def compare_answer(recording: Mapping[str, Any], answer: Answer, names: Names) -> list[Finding]:
    """Every difference between one recording and one answer."""
    found: list[Finding] = []
    want = recording["status"]
    if type(want) is not type(answer.status) or want != answer.status:
        status = answer.status
        found.append(Finding("status", "status changed", want, status, value=status))
    headers = dict(answer.headers)
    found += compare(recording.get("headers", {}), headers, names, at="headers")
    found += compare(
        recording["body"],
        answer.body,
        names,
        unordered=RULES.unordered_paths(recording["operation"]),
    )
    return [
        replace(f, message="error code changed")
        if f.path in ("/code", "/error") and f.message == "value changed"
        else f
        for f in found
    ]


# --- varying numbers and unordered lists ------------------------------------------


def mark_numbers(value: Any, paths: frozenset[str], at: str = "") -> Any:
    """Replace each listed number of an answer by its type, for recording."""
    if isinstance(value, dict):
        return {k: mark_numbers(v, paths, f"{at}/{k}") for k, v in value.items()}
    if isinstance(value, list):
        return [mark_numbers(v, paths, f"{at}/{i}") for i, v in enumerate(value)]
    if at in paths and type(value) in (int, float):
        return "<number>" if type(value) is float else "<integer>"
    return value


def sort_unordered(value: Any, paths: frozenset[str], names: Names | None, at: str = "") -> Any:
    """Put each list whose order is not promised in one order, for recording.

    ``names`` is ``None`` for a body that holds placeholders already.
    """
    if isinstance(value, dict):
        return {k: sort_unordered(v, paths, names, f"{at}/{k}") for k, v in value.items()}
    if isinstance(value, list):
        if at in paths:
            shown = value if names is None else names.render(value)
            order = sorted(range(len(value)), key=lambda i: _text(shown[i]))
            value = [value[i] for i in order]
        return [sort_unordered(v, paths, names, f"{at}/{i}") for i, v in enumerate(value)]
    return value


def _paths(value: Any, wanted: Callable[[Any], bool], at: str = "") -> set[str]:
    found = {at} if wanted(value) else set()
    items: Iterable[tuple[Any, Any]] = ()
    if isinstance(value, dict):
        items = value.items()
    elif isinstance(value, list):
        items = enumerate(value)
    for key, item in items:
        found |= _paths(item, wanted, f"{at}/{key}")
    return found


def rule_faults(rules: Rules, recordings: Iterable[Mapping[str, Any]]) -> list[str]:
    """Entries of the two lists that nothing uses, and number marks nothing lists."""
    numbers: set[tuple[str, str]] = set()
    lists: set[tuple[str, str]] = set()
    for recording in recordings:
        operation, body = recording["operation"], recording["body"]
        numbers |= {(operation, p) for p in _paths(body, lambda v: str(v) in NUMBER_MARKS)}
        lists |= {(operation, p) for p in _paths(body, lambda v: isinstance(v, list))}
    listed = {(e["operation"], e["path"]) for e in rules.varying_numbers}
    loose = {(e["operation"], e["path"]) for e in rules.unordered}
    return (
        [f"varying number not used: {o} {p}" for o, p in sorted(listed - numbers)]
        + [f"varying number not listed: {o} {p}" for o, p in sorted(numbers - listed)]
        + [f"unordered list not used: {o} {p}" for o, p in sorted(loose - lists)]
    )


# --- outcomes ---------------------------------------------------------------------


def _code(error: Any) -> str:
    if isinstance(error, dict):
        return str(error.get("code") or error.get("error") or _text(error))
    return str(error)


def _item_errors(value: Any, at: str = "") -> dict[str, str]:
    out: dict[str, str] = {}
    if isinstance(value, dict):
        for key, item in value.items():
            path = f"{at}/{key}"
            if key in ("error", "dry_run_error") and item is not None:
                out[path] = _code(item)
            elif key == "errors" and isinstance(item, list):
                out |= {f"{path}/{i}": _code(e) for i, e in enumerate(item)}
            else:
                out |= _item_errors(item, path)
    elif isinstance(value, list):
        for i, item in enumerate(value):
            out |= _item_errors(item, f"{at}/{i}")
    return out


def outcome(surface: str, answer: Answer) -> dict[str, Any]:
    """What happened, in the form ``expect`` is written in.

    An MCP refusal is read from the body, because version 3 marks it as a success.
    The code is in ``error`` or in ``code``. A document's own ``pipeline_error`` is
    its state and not an error of the call.
    """
    body = answer.body if isinstance(answer.body, dict) else {}
    code = body.get("code")
    if surface == "mcp":
        if isinstance(body.get("error"), str):
            code = body["error"]
        refused = answer.status != "ok" or ("message" in body and isinstance(code, str))
    else:
        refused = not (isinstance(answer.status, int) and 200 <= answer.status < 300)
    if refused:
        return {"refused": str(code or body.get("text") or "no code")}
    errors = _item_errors(answer.body)
    return {"succeeded": True, **({"item_errors": errors} if errors else {})}


def surface_of(request: Mapping[str, Any]) -> str:
    """``mcp`` for a tool call, otherwise ``rest``."""
    return "mcp" if "tool" in request else "rest"


# --- accepted differences ---------------------------------------------------------

SOURCES: Final = frozenset(
    {
        "SAGE v4 Contract",
        "SAGE v4 Rename List",
        "SAGE v4 Response Examples",
        "SAGE v4 Ingest Schema",
    }
)
_PRIVATE: Final = re.compile(
    r"\bT-\d{4}\b|\b[0-9a-f]{8}(?:_|\b)|\b[0-9a-f]{8}-[0-9a-f]{4}-|https?://|www\.|@"
)
_LONGEST_TEXT: Final = 200


def _vague(value: Any, held: Iterable[str]) -> bool:
    """Whether an accepted value would let more than one value pass.

    A bare kind, such as ``<time>``, names no value. One named ``new`` takes whatever
    it meets first, so it is allowed only where a recording of the same sequence has
    it: then it is a value version 3 showed too, in another place.
    """
    texts = [text for _, text in walk(value)]
    bare = re.compile(rf"<({'|'.join(RULES.kinds)})>")
    named = {m[0] for text in texts for m in RULES.mark.finditer(text) if m[2].startswith("new ")}
    return any(bare.search(t) or t in NUMBER_MARKS for t in texts) or not named <= set(held)


def held_names(recordings: Mapping[str, Mapping[str, Any]], call: str) -> set[str]:
    """Every placeholder in the recordings of the sequence ``call`` belongs to."""
    sequence = call.partition("/")[0]
    return {
        m[0]
        for other, recording in recordings.items()
        if other.partition("/")[0] == sequence
        for _, text in walk([recording.get("headers"), recording.get("body")])
        for m in RULES.mark.finditer(text)
    }


def entry_faults(entry: Any, recordings: Mapping[str, Mapping[str, Any]]) -> list[str]:
    """Everything wrong with one entry of ``differences.yaml``."""
    keys = {"call", "at", "becomes", "required_by"}
    if not isinstance(entry, dict) or set(entry) != keys:
        return [f"an entry has exactly the keys {sorted(keys)}"]
    faults: list[str] = []
    call, at, becomes, cited = (entry[k] for k in ("call", "at", "becomes", "required_by"))
    if "*" in f"{call}{at}":
        faults.append("wildcard")
    elif call not in recordings:
        faults.append("no such call")
    if not isinstance(at, str) or not (at == "status" or at.startswith(("/", "headers/"))):
        faults.append("at is neither a path, a header nor status")
    if not isinstance(becomes, dict) or not (
        set(becomes) == {"value"} or (set(becomes) == {"absent"} and becomes["absent"] is True)
    ):
        faults.append("becomes is neither a value nor absent")
    elif "value" in becomes and _vague(becomes["value"], held_names(recordings, str(call))):
        faults.append("becomes lets more than one value pass")
    if not isinstance(cited, dict) or set(cited) != {"source", "section", "text"}:
        return [*faults, "required_by has exactly the keys source, section and text"]
    source, section, text = (str(cited[k] or "").strip() for k in ("source", "section", "text"))
    if source not in SOURCES and not re.fullmatch(r"CAS-ADR-\d{3}", source):
        faults.append("source is not an approved text")
    if not section:
        faults.append("no section")
    if not text:
        faults.append("no text")
    elif len(text) > _LONGEST_TEXT or "\n" in text:
        faults.append("text is longer than one short sentence")
    if _PRIVATE.search(text):
        faults.append("text holds an id, an address or a person")
    return faults


def difference_faults(data: Any, recordings: Mapping[str, Mapping[str, Any]]) -> list[str]:
    """Everything wrong with the contents of ``differences.yaml``."""
    if not isinstance(data, dict) or set(data) != {"differences"}:
        return ["the file has exactly the key differences"]
    entries = data["differences"]
    if not isinstance(entries, list):
        return ["differences is a list"]
    faults: list[str] = []
    seen: set[tuple[str, str]] = set()
    for i, entry in enumerate(entries):
        wrong = entry_faults(entry, recordings)
        if not wrong:
            if (entry["call"], entry["at"]) in seen:
                wrong = ["repeated"]
            seen.add((entry["call"], entry["at"]))
        faults += [f"entry {i}: {fault}" for fault in wrong]
    return faults


def read_differences(
    path: Path, recordings: Mapping[str, Mapping[str, Any]]
) -> list[dict[str, Any]]:
    """The accepted differences. Raises when any entry breaks a rule."""
    data = yaml.safe_load(path.read_text())
    if faults := difference_faults(data, recordings):
        raise ValueError(f"{path.name}: {'; '.join(faults)}")
    return data["differences"]


def _becomes(value: Any, finding: Finding, names: Names) -> bool:
    """Whether what was found is exactly ``value``, its placeholders included."""
    field_name = finding.path.rpartition("/")[2]
    if compare(value, finding.value, names.copy(), name=field_name):
        return False
    compare(value, finding.value, names, name=field_name)
    return True


def apply_differences(
    entries: Sequence[Mapping[str, Any]], findings: Sequence[Finding], names: Names
) -> list[Finding]:
    """The findings no entry excuses, and a finding for each entry nothing used."""
    left = list(findings)
    unused: list[Finding] = []
    for entry in entries:
        becomes = entry["becomes"]
        for finding in left:
            if (finding.call, finding.path) != (entry["call"], entry["at"]):
                continue
            missing = finding.message in ("field missing", "item missing")
            if (
                missing
                if "absent" in becomes
                else not missing and _becomes(becomes["value"], finding, names)
            ):
                left.remove(finding)
                break
        else:
            message = "listed difference was not found"
            unused.append(Finding(entry["at"], message, call=entry["call"]))
    return left + unused

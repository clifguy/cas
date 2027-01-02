"""Record version 3's answers: ``python -m tests.replay.record <sequence>``.

Fills in the answers a sequence does not have yet, after checking those it has. With
``--out <folder>`` it records the whole sequence into another folder instead, and
compares nothing. It writes nothing at all unless every call ends as it must.
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

from tests.replay.comparison import (
    RULES,
    Finding,
    compare_answer,
    mark_numbers,
    outcome,
    surface_of,
)
from tests.replay.known_values import split_whole_seconds
from tests.replay.replay import (
    CALL_LIST,
    RECORDINGS,
    call_name,
    folder_faults,
    listed_calls,
    play,
    read_sequence,
    recording_faults,
)
from tests.replay.server import VERSION_3, Checkout, running_server, version_3


class NotRecorded(Exception):
    """Something was not as it must be, so nothing was written."""


def file_text(recording: Mapping[str, Any]) -> str:
    """A recording as it is written. Sorted, because the order of keys is not promised."""
    return json.dumps(recording, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def record(
    sequence: str,
    checkout: Checkout,
    root: Path = RECORDINGS,
    *,
    afresh: bool = False,
    **extra: Any,
) -> dict[str, dict[str, Any]]:
    """Run a sequence on version 3 and return its complete recordings.

    An answer already recorded is compared and kept. With ``afresh`` it is ignored.

    Raises:
        NotRecorded: A call did not end as its ``expect`` states, a recorded answer
            differs, or a stored value is not as it must be.
    """
    recordings = read_sequence(sequence, root)
    faults = [f"{sequence}: {f}" for f in folder_faults(root)]
    if not recordings:
        faults.append(f"there is no sequence called {sequence}")
    # By name: a call put in the middle gives the later ones another number.
    present = {call_name(call) for call in recordings}
    faults += [
        f"{call}: is listed but has no file"
        for call in listed_calls()
        if call.startswith(f"{sequence}/") and call_name(call) not in present
    ]
    for call, recording in recordings.items():
        answered = "status" in recording or "body" in recording
        faults += [f"{call}: {f}" for f in recording_faults(recording, answered=answered)]
    if faults:
        raise NotRecorded("; ".join(faults))
    complete: dict[str, dict[str, Any]] = {}
    renamed: Mapping[str, str] = {}
    before: list[Finding] = []
    findings: list[Finding] = []
    with running_server(checkout, **extra) as server:
        for one in play(server, recordings, before):
            recording = dict(recordings[one.call])
            answered = "status" in recording
            found = split_whole_seconds(one.stored)[0]
            if one.answer is None:
                findings += [replace(f, call=one.call) for f in found]
                continue
            happened = outcome(surface_of(recording["request"]), one.answer)
            if happened != recording["expect"]:
                message = "did not end as expected"
                found.append(Finding("call", message, recording["expect"], happened))
            elif answered and not afresh:
                found += compare_answer(recording, one.answer, one.names)
            else:
                if answered:
                    # Only to take over the names it gives to values never stored.
                    compare_answer(recording, one.answer, one.names)
                body = one.names.render(one.answer.body, mint=True)
                numbers = RULES.number_paths(recording["operation"])
                recording |= {
                    "recorded_from": VERSION_3,
                    "status": one.answer.status,
                    "body": mark_numbers(body, numbers),
                }
                recording.pop("headers", None)
                if one.answer.headers:
                    recording["headers"] = one.names.render(dict(one.answer.headers), mint=True)
            findings += [replace(f, call=one.call) for f in found]
            complete[one.call] = recording
            renamed = one.names.renamed
    findings += split_whole_seconds(before)[0]
    if findings:
        raise NotRecorded("\n".join(map(str, findings)))
    return {call: _rename(recording, renamed) for call, recording in complete.items()}


def _rename(value: Any, renamed: Mapping[str, str]) -> Any:
    if isinstance(value, dict):
        return {_rename(k, renamed): _rename(v, renamed) for k, v in value.items()}
    if isinstance(value, list):
        return [_rename(item, renamed) for item in value]
    if isinstance(value, str):
        return RULES.mark.sub(lambda m: renamed.get(m[0], m[0]), value)
    return value


def write(recordings: Mapping[str, Mapping[str, Any]], root: Path) -> None:
    """Write the recordings, one file for each call."""
    for call, recording in recordings.items():
        path = root / f"{call}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(file_text(recording), encoding="utf-8")


def main() -> None:
    """Record one sequence from version 3."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("sequence")
    parser.add_argument("--out", type=Path, help="record the whole sequence here instead")
    arguments = parser.parse_args()
    with version_3() as checkout:
        made = record(arguments.sequence, checkout, RECORDINGS, afresh=arguments.out is not None)
    if arguments.out is not None:
        write(made, arguments.out)
    else:
        write(made, RECORDINGS)
        # A lost recording was refused above, so no call is taken off the list here.
        others = [c for c in listed_calls() if not c.startswith(f"{arguments.sequence}/")]
        listed = sorted([*others, *made])
        CALL_LIST.write_text("".join(f"{call}\n" for call in listed), encoding="utf-8")
    print(f"recorded {len(made)} calls of {arguments.sequence}")


if __name__ == "__main__":
    main()

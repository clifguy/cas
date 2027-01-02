"""The invented vault has every feature the recorded calls need."""

from __future__ import annotations

import copy
import json
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from tests.replay.client import send
from tests.replay.comparison import RULES, outcome
from tests.replay.server import Server, running_server, this_checkout
from tests.replay.vault import (
    CONFIG,
    FEATURES,
    SOURCE,
    STEPS,
    VAULT,
    Facts,
    build_vault,
    copy_files,
    name_run,
    read_facts,
)


@pytest.fixture(scope="module")
def built() -> Iterator[tuple[Server, Facts]]:
    with running_server(this_checkout()) as server:
        copy_files(server.files)
        build_vault(server, name_run(server))
        yield server, read_facts(server)


def _remove(facts: Facts, **fields: Any) -> None:
    for document in facts.having(**fields):
        del facts.documents[document["id"]]


def _keep_types(**unwanted: Any) -> Callable[[Facts], None]:
    def change(facts: Facts) -> None:
        for doc_type in facts.config["document_types"]["doc_types"]:
            for key in unwanted:
                doc_type.pop(key, None)

    return change


def _unlink(facts: Facts) -> None:
    facts.links.clear()


def _unlink_split(facts: Facts) -> None:
    for link in [x for x in facts.links if len(facts.replaced_by(x["target_id"])) > 1]:
        facts.links.remove(link)


def _drop_last_of_chain(facts: Facts) -> None:
    for link in [x for x in facts.links if "opening_hours" in x["source_id"]][:1]:
        facts.links.remove(link)


REMOVALS: dict[str, Callable[[Facts], None]] = {
    "two document types": lambda f: (
        [_remove(f, doc_type=t) for t in ("request", "notice", "misc")] and None
    ),
    "typed metadata": _keep_types(metadata_schema=True),
    "a uniqueness rule": _keep_types(unique_keys=True),
    "a chain of three versions": _drop_last_of_chain,
    "a split chain": _unlink_split,
    "a replaced document that is current again": lambda f: _remove(
        f, title="Fire drill", version_label="v1"
    ),
    "two current documents with the same title, project and type": lambda f: _remove(
        f, title="Cafe menu"
    ),
    "a staged link": lambda f: f.staged.clear(),
    "a document awaiting review": lambda f: _remove(f, metadata_confirmed=False),
    "an archived document": lambda f: _remove(f, title="Old map"),
    "a completed document": lambda f: _remove(f, lifecycle_status="completed"),
    "a failed document": lambda f: _remove(f, pipeline_status="failed"),
    "a supersede that leads to another state than archived": lambda f: _remove(
        f, lifecycle_status="withdrawn"
    ),
}


@pytest.mark.parametrize("feature", FEATURES)
def test_vault_has(feature: str, built: tuple[Server, Facts]) -> None:
    assert FEATURES[feature](built[1])


@pytest.mark.parametrize("feature", FEATURES)
def test_missing_feature_is_noticed(feature: str, built: tuple[Server, Facts]) -> None:
    facts = copy.deepcopy(built[1])
    REMOVALS[feature](facts)
    assert not FEATURES[feature](facts)


def test_second_request_with_the_same_id_is_refused(built: tuple[Server, Facts]) -> None:
    server, _ = built
    path = server.files / "second-request.md"
    path.write_text("# Second request\n\nA stool.\n")

    def store(request_id: str) -> Any:
        body = {
            "source": str(path),
            "metadata": {"title": "Second request", "doc_type": "request"},
            "tier3_metadata": {"request_id": request_id},
        }
        request = {"method": "POST", "path": f"/sage_vaults/{VAULT}/documents", "json": body}
        answer = send(server, request)
        server.settle()
        return outcome("rest", answer)

    assert store("REQ-001") == {"refused": "tier3_unique_constraint_violation"}
    assert store("REQ-077") == {"succeeded": True}


def test_every_document_has_its_own_date() -> None:
    dates = [s["request"]["json"]["metadata"]["document_date"] for s in STEPS if s.get("stores")]
    assert len(dates) == len(set(dates)) == 18


def _texts(value: Any) -> Iterator[str]:
    if isinstance(value, dict):
        for key, item in value.items():
            yield from _texts(key)
            yield from _texts(item)
    elif isinstance(value, list):
        for item in value:
            yield from _texts(item)
    elif isinstance(value, str):
        yield value


def test_no_vault_text_looks_like_a_replaced_kind() -> None:
    files = list((SOURCE / "files").iterdir())
    texts = [p.name for p in files] + [p.read_text() for p in files]
    texts += [RULES.mark.sub("", t) for t in _texts([CONFIG, STEPS])]
    assert len(texts) > 100
    for text in texts:
        for kind, pattern in RULES.patterns:
            assert not pattern.search(text), f"{text!r} looks like a {kind}"
    assert not RULES.mark.search(json.dumps([p.read_text() for p in files]))


def test_every_copied_file_has_a_fixed_time_of_its_own(tmp_path: Path) -> None:
    """Each time is long before the run, so none can be taken for one the run stored."""
    taken = []
    for name in ("one", "two"):
        (tmp_path / name).mkdir()
        copy_files(tmp_path / name)
        taken.append({p.name: p.stat().st_mtime for p in (tmp_path / name).iterdir()})
    assert taken[0] == taken[1]
    assert len(set(taken[0].values())) == len(list((SOURCE / "files").iterdir()))
    assert max(taken[0].values()) < datetime(2011, 1, 1, tzinfo=UTC).timestamp()

"""Build the invented vault, and say which features it has."""

from __future__ import annotations

import os
import shutil
import zlib
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

import yaml

from tests.replay.client import send
from tests.replay.comparison import Names, outcome, surface_of
from tests.replay.known_values import Store, name_files
from tests.replay.server import Server

SOURCE: Final = Path(__file__).with_name("invented_vault")
CONFIG: Final[dict[str, Any]] = yaml.safe_load((SOURCE / "config.yaml").read_text())
STEPS: Final[list[dict[str, Any]]] = yaml.safe_load((SOURCE / "steps.yaml").read_text())
VAULT: Final[str] = CONFIG["vault"]["id"]
_ROOT: Final = f"/sage_vaults/{VAULT}"
#: 2001-01-01, in seconds. Well in the past, so no file is ever newer than its document.
_FIRST_TIME: Final = 978_307_200
_TEN_YEARS: Final = 10 * 365 * 86_400


def copy_files(folder: Path) -> None:
    """Copy the source files, each with a fixed modification time of its own.

    The time follows from the file's name, so adding a file changes no other.
    """
    times: dict[int, str] = {}
    for path in sorted((SOURCE / "files").iterdir()):
        changed = _FIRST_TIME + zlib.crc32(path.name.encode()) % _TEN_YEARS
        if changed in times:
            raise ValueError(f"{path.name} and {times[changed]} get the same time; rename one")
        times[changed] = path.name
        copied = shutil.copyfile(path, folder / path.name)
        os.utime(copied, (changed, changed))


def name_run(server: Server) -> Names:
    """Name this run's places and build, and its source files."""
    names = Names(started=server.started)
    names.bind("place", "files", str(server.files), given=True)
    names.bind("place", "vaults", str(server.vaults), given=True)
    names.bind("place", "home", str(server.home), given=True)
    names.bind("place", "server", server.address, given=True)
    names.bind("place", "database", server.database, given=True)
    names.bind_field("host", "database host", server.database_host)
    names.bind_field("user", "database user", server.database_user)
    # As Git gives them, not as the server reports them.
    names.bind("build", "full", server.checkout.build.full, given=True)
    names.bind("build", "release", server.checkout.build.release, given=True)
    name_files(names, server.files)
    return names


def _build_call(server: Server, names: Names, step: str, request: Mapping[str, Any]) -> Any:
    filled = names.fill(request)
    answer = send(server, filled)
    happened = outcome(surface_of(filled), answer)
    if happened != {"succeeded": True}:
        raise server.fault(f"step {step} of the invented vault gave {happened}: {answer.body}")
    server.settle()
    return answer.body


def build_vault(server: Server, names: Names) -> Store:
    """Create the vault and run its steps. Returns its store, every document named."""
    create = {"method": "POST", "path": "/sage_vaults", "json": {"config": CONFIG}}
    _build_call(server, names, "create", create)
    store = Store(server.conn, VAULT)
    for step in STEPS:
        body = _build_call(server, names, step["step"], step["request"])
        if step.get("stores"):
            document_id = body["document"]["id"]
            store.documents[document_id] = step["step"]
            names.bind("document", step["step"], document_id[:8])
    return store


# --- features ---------------------------------------------------------------------


@dataclass
class Facts:
    """What the vault holds, read through REST."""

    documents: dict[str, dict[str, Any]]
    links: list[dict[str, Any]]
    staged: list[dict[str, Any]]
    config: dict[str, Any]

    def having(self, **fields: Any) -> list[dict[str, Any]]:
        """The documents whose fields have these values."""
        return [
            d
            for d in self.documents.values()
            if all(d.get(name) == value for name, value in fields.items())
        ]

    def replaced_by(self, document_id: str) -> list[str]:
        """The ids of the versions that directly follow a document."""
        return [
            link["source_id"]
            for link in self.links
            if link["edge_type"] == "supersedes" and link["target_id"] == document_id
        ]


def read_facts(server: Server) -> Facts:
    """Read every document, link and staged link, and the settings."""

    def read(method: str, path: str, **more: Any) -> Any:
        answer = send(server, {"method": method, "path": f"{_ROOT}{path}", **more})
        if outcome("rest", answer) != {"succeeded": True}:
            raise server.fault(f"{method} {path} gave {answer.status}: {answer.body}")
        return answer.body

    listed = read("POST", "/discover", json={"mode": "catalog", "limit": 100})
    links = read("POST", "/discover", json={"mode": "catalog", "target": "edges", "limit": 100})
    for page in (listed, links):
        if len(page["results"]) != page["total_available"]:
            raise server.fault("the vault no longer fits on one page; read the next one too")
    ids = [row["document"]["id"] for row in listed["results"]]
    return Facts(
        documents={i: read("GET", f"/documents/{i}") for i in ids},
        links=links["results"],
        staged=read("GET", "/staging-edges")["items"],
        config=read("GET", "/config"),
    )


def _types(facts: Facts) -> list[dict[str, Any]]:
    used = {d["doc_type"] for d in facts.documents.values()}
    return [t for t in facts.config["document_types"]["doc_types"] if t["value"] in used]


def _chain_of_three(facts: Facts) -> bool:
    for first in facts.documents:
        second = facts.replaced_by(first)
        third = facts.replaced_by(second[0]) if len(second) == 1 else []
        if len(third) == 1 and not facts.replaced_by(third[0]):
            return True
    return False


def _two_alike(facts: Facts) -> bool:
    seen: set[tuple[str, str, str]] = set()
    for d in facts.having(lifecycle_status="active"):
        key = (d["title"], d.get("project") or "", d["doc_type"])
        if key[1] and key in seen:
            return True
        seen.add(key)
    return False


def _another_end(facts: Facts) -> bool:
    ends = {
        (t["to_state"], doc_type)
        for t in facts.config["lifecycle"]["transitions"]
        if t["action"] == "supersede" and t["to_state"] != "archived"
        for doc_type in t.get("doc_types") or []
    }
    return any(
        facts.replaced_by(i) and (d["lifecycle_status"], d["doc_type"]) in ends
        for i, d in facts.documents.items()
    )


FEATURES: Final[dict[str, Callable[[Facts], bool]]] = {
    "two document types": lambda f: len(_types(f)) >= 2,
    "typed metadata": lambda f: any(t.get("metadata_schema") for t in _types(f)),
    "a uniqueness rule": lambda f: any(t.get("unique_keys") for t in _types(f)),
    "a chain of three versions": _chain_of_three,
    "a split chain": lambda f: any(len(f.replaced_by(i)) > 1 for i in f.documents),
    "a replaced document that is current again": lambda f: any(
        f.replaced_by(d["id"]) for d in f.having(lifecycle_status="active")
    ),
    "two current documents with the same title, project and type": _two_alike,
    "a staged link": lambda f: bool(f.staged),
    "a document awaiting review": lambda f: bool(f.having(metadata_confirmed=False)),
    "an archived document": lambda f: any(
        not f.replaced_by(d["id"]) for d in f.having(lifecycle_status="archived")
    ),
    "a completed document": lambda f: bool(f.having(lifecycle_status="completed")),
    "a failed document": lambda f: bool(f.having(pipeline_status="failed")),
    "a supersede that leads to another state than archived": _another_end,
}

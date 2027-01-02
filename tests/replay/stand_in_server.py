"""Start the ``sage`` found on the path, with stand-in models.

Run as a script by ``server.py``. It imports nothing from ``tests``, because the
checkout it runs, which may be version 3, is the only thing on its path.

It answers one-word questions on standard input through the pipe whose number is in
``REPLAY_CONTROL_FD``. ``state`` reports how much work is claimed or running, and the
fingerprint of each vault's settings. ``remote`` makes the server treat the caller's
files as out of reach, which is when it offers upload and download recipes. When
standard input closes, the server stops.
"""

from __future__ import annotations

import json
import os
import runpy
import signal
import sys
import threading
from typing import Any

os.environ["SAGE_TEST_STUB_PROVIDERS"] = "1"

# A test of the check itself names a file that puts a fault into this server.
if planted := os.environ.get("REPLAY_PLANTED_FAULT"):
    runpy.run_path(planted)

import sage  # noqa: E402 -- the stand-ins must be chosen first
from sage import profiles  # noqa: E402
from sage.adapters import stubs  # noqa: E402
from sage.build_info import RELEASE_VERSION, VERSION_WITH_BUILD  # noqa: E402
from sage.services.ingestion import IngestionService  # noqa: E402

#: A text holding this line gets no abstract. Nothing else makes a document fail.
REFUSED_TEXT = "STAND-IN MODEL: REFUSE"

# The plain stand-in returns zeros, with which a search by meaning finds nothing.
stubs.StubEmbeddingProvider.embed = stubs.SeededEmbeddingProvider.embed
_plain_abstract = stubs.StubAbstractionProvider.generate_abstract


async def _generate_abstract(
    self: Any, text: str, max_tokens: int, doc_type: str | None = None
) -> str:
    if REFUSED_TEXT in text:
        raise RuntimeError("the stand-in model refused this text")
    return await _plain_abstract(self, text, max_tokens, doc_type)


stubs.StubAbstractionProvider.generate_abstract = _generate_abstract

_remote = threading.Event()
_reachable = profiles.caller_local_filesystem_available
profiles.caller_local_filesystem_available = lambda profile: (
    not _remote.is_set() and _reachable(profile)
)

_services: list[Any] = []
_start_service = IngestionService.__init__


def _remember_service(self: Any, *args: Any, **kwargs: Any) -> None:
    _start_service(self, *args, **kwargs)
    _services.append(self)


IngestionService.__init__ = _remember_service


def _state() -> dict[str, Any]:
    # A missing attribute raises, and the error is reported: never "nothing running".
    return {
        "busy": sum(len(s._inflight) + int(s._ingests_running) for s in _services),
        "fingerprints": {s._config.vault.id: s._config.fingerprint() for s in _services},
    }


def _answer_questions(control: Any) -> None:
    for line in sys.stdin:
        try:
            if line.strip() == "remote":
                _remote.set()
            elif line.strip() != "state":
                raise ValueError(f"unknown question {line!r}")
            answer = _state()
        except Exception as exc:
            answer = {"error": f"{type(exc).__name__}: {exc}"}
        print(json.dumps(answer), file=control, flush=True)
    # The process that started this one is gone, so nothing else would stop it.
    os.kill(os.getpid(), signal.SIGTERM)


if __name__ == "__main__":
    pipe = os.fdopen(int(os.environ["REPLAY_CONTROL_FD"]), "w")
    hello = {"sage": sage.__file__, "build": VERSION_WITH_BUILD, "release": RELEASE_VERSION}
    print(json.dumps(hello), file=pipe, flush=True)
    threading.Thread(target=_answer_questions, args=(pipe,), daemon=True).start()

    from sage.__main__ import main

    main()

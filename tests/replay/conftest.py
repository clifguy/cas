"""The one recording that tests of the check itself make."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.replay.planted import OWN_CALLS
from tests.replay.record import record, write
from tests.replay.server import this_checkout


@pytest.fixture(scope="session")
def own(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A folder with the sequence ``own``, recorded from this checkout. Only read it.

    So a fault planted in a server of this checkout is the only difference there is,
    whatever later versions change.
    """
    root = tmp_path_factory.mktemp("own")
    write(OWN_CALLS, root)
    write(record("own", this_checkout(), root), root)
    return root

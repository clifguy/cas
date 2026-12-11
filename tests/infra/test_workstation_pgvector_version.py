"""Report a pgvector library whose release differs from the declared one.

The parity gate proves the workflows bind their service images to the declared
pgvector release; it cannot prove the image behind that tag carries it. This
asks the server the suite runs against which release its ``vector`` extension
library is, which is where both a mis-derived tag and a workstation upgraded
by Homebrew show up.

The disposition follows the Postgres major check beside it: in CI the service
image's tag is derived from ``versions.json``, so a mismatch is a gate failure;
on a workstation the library is the developer's own, so it warns on every run.
"""

from __future__ import annotations

import os
import warnings
from typing import Final

import pytest

from tests.helpers.versions import pgvector_version


class PgvectorReleaseDriftWarning(UserWarning):
    """The pgvector library under test is not the declared release."""


_CI_ENV_VAR: Final[str] = "CI"

# The library release the server would install, from the extension's control
# file. ``installed_version`` is per database and lags until an ALTER EXTENSION
# UPDATE, so it describes one database's catalog rather than the library.
_LIBRARY_RELEASE_SQL: Final[str] = (
    "SELECT default_version FROM pg_available_extensions WHERE name = 'vector'"
)


def report_release_drift(library: str, declared: str, *, in_ci: bool) -> None:
    """Fail under CI, warn otherwise, when the two releases differ.

    Split out from the test so the disposition can be exercised without a
    database -- see the controls at the end of this module.
    """
    if library == declared:
        return
    message = (
        f"the pgvector library under test is release {library}, but versions.json "
        f"declares release {declared}. "
    )
    if in_ci:
        raise AssertionError(
            message + "In CI the service container's image tag is derived from that "
            "declaration, so this means the derivation did not take effect."
        )
    warnings.warn(
        message + "Index behavior that differs between releases will differ here "
        "from CI and from the deployed server.",
        PgvectorReleaseDriftWarning,
        stacklevel=2,
    )


def test_library_release_matches_the_declared_release() -> None:
    """The server the suite connects to carries the declared pgvector release."""
    dsn = os.environ.get("SAGE_TEST_PG_DSN")
    if not dsn:
        pytest.skip("SAGE_TEST_PG_DSN unset; no server to ask")
    psycopg = pytest.importorskip("psycopg")

    with psycopg.connect(dsn, autocommit=True, connect_timeout=5) as conn:
        row = conn.execute(_LIBRARY_RELEASE_SQL).fetchone()
    assert row, (
        f"the server offers no `vector` extension; install pgvector {pgvector_version()}, "
        "the release versions.json declares"
    )

    report_release_drift(
        str(row[0]),
        pgvector_version(),
        in_ci=bool(os.environ.get(_CI_ENV_VAR)),
    )


# --------------------------------------------------------------------------- #
# Anti-coincidental controls                                                   #
#                                                                             #
# The check above skips without a DSN and is silent when the releases agree,   #
# so on its own it never demonstrates that it can report anything. These       #
# drive the disposition directly.                                              #
# --------------------------------------------------------------------------- #


def test_control_matching_releases_neither_fail_nor_warn() -> None:
    """Agreement is silent on both arms."""
    for in_ci in (True, False):
        with warnings.catch_warnings():
            warnings.simplefilter("error", PgvectorReleaseDriftWarning)
            report_release_drift("0.8.7", "0.8.7", in_ci=in_ci)


def test_control_drift_fails_under_ci() -> None:
    """A mismatch is a hard failure on the CI arm."""
    with pytest.raises(AssertionError, match="did not take effect"):
        report_release_drift("1.0.0", "0.8.7", in_ci=True)


def test_control_drift_warns_off_ci() -> None:
    """A mismatch warns, and does not raise, on the workstation arm."""
    with pytest.warns(PgvectorReleaseDriftWarning, match="release 1.0.0"):
        report_release_drift("1.0.0", "0.8.7", in_ci=False)

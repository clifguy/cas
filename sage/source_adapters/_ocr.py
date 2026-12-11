"""OCR scheduling and scratch-directory helpers shared by source adapters.

OCR is blocking (it drives the ``tesseract`` binary, directly or through
``ocrmypdf``), so adapters run it off the event loop on one process-wide
executor. Its intermediates are routed off ``/tmp`` because leptonica, which
tesseract uses to read images, cannot open a ``/tmp``-rooted path on macOS.
"""

import contextlib
import os
import tempfile
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor

# Path prefixes leptonica (via tesseract/ocrmypdf) cannot read on macOS: it
# rewrites a leading ``/tmp`` in an image path to the Darwin per-user temp dir
# and then fails to open the file.
TMP_PREFIXES = ("/tmp", "/private/tmp")  # noqa: S108 -- comparison target, not a write path


def safe_ocr_tempdir() -> str | None:
    """Return a non-``/tmp`` directory for OCR intermediates, or ``None``.

    OCR tools build intermediate rasters under ``tempfile.tempdir`` and hand
    their paths to tesseract. On macOS, leptonica cannot read an image rooted
    under ``/tmp`` (see ``TMP_PREFIXES``), so when the process temp dir
    resolves under ``/tmp`` the raster must be routed elsewhere: ``$TMPDIR``
    when it is itself off ``/tmp``, otherwise ``~/.cache``. Returns ``None``
    (a no-op signal) when the temp dir is already safe.
    """
    if not tempfile.gettempdir().startswith(TMP_PREFIXES):
        return None
    env_tmp = os.environ.get("TMPDIR") or ""
    if env_tmp and not env_tmp.startswith(TMP_PREFIXES):
        base = env_tmp
    else:
        base = os.path.expanduser("~/.cache")
    os.makedirs(base, exist_ok=True)
    return base


@contextlib.contextmanager
def ocr_tempdir_off_tmp() -> Iterator[None]:
    """Scope ``tempfile.tempdir`` off ``/tmp`` for an OCR call, or no-op.

    A near no-op where the process temp dir already resolves off ``/tmp``
    (``safe_ocr_tempdir`` returns ``None``); otherwise point
    ``tempfile.tempdir`` at the safe base for the duration of the call so an
    intermediate raster lands where leptonica can read it, restoring the prior
    value afterward.
    """
    base = safe_ocr_tempdir()
    if base is None:
        yield
        return
    saved = tempfile.tempdir
    tempfile.tempdir = base
    try:
        yield
    finally:
        tempfile.tempdir = saved


_OCR_EXECUTOR: ThreadPoolExecutor | None = None


def get_ocr_executor() -> ThreadPoolExecutor:
    """Return the process-wide OCR executor, creating it on first use.

    OCR runs off the event loop on a dedicated thread -- the same offload idiom
    the embedding and abstraction stages use. ``max_workers=1`` serializes OCR
    across every adapter that uses it: ocrmypdf keeps process-global plugin
    state that is unsafe to run concurrently, and one worker bounds peak memory
    on a single small replica. Module-level so it is shared across adapters and
    lives for the process, never leaking a thread per projection.
    """
    global _OCR_EXECUTOR
    if _OCR_EXECUTOR is None:
        _OCR_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix="sage-ocr")
    return _OCR_EXECUTOR

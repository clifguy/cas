"""How a delivered source or projection file is sent."""

import re
from urllib.parse import quote

from starlette.responses import StreamingResponse
from starlette.types import Receive, Scope, Send

from sage.vault_source_binding import OpenedSource

_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


def attachment_disposition(filename: str) -> str:
    """An ``attachment`` disposition naming ``filename``.

    Control characters are dropped and backslashes and quotes replaced, so the
    header is always well formed whatever name a document was retained under;
    a non-ASCII name is also carried percent-encoded in ``filename*``.
    """
    name = _CONTROL.sub("", filename).replace("\\", "_").replace('"', "_")
    disposition = f'attachment; filename="{name}"'
    if not name.isascii():
        disposition = (
            f'attachment; filename="{name.encode("ascii", "replace").decode()}"; '
            f"filename*=UTF-8''{quote(name)}"
        )
    return disposition


def delivery_headers(filename: str, size: int) -> dict[str, str]:
    """The headers a raw byte delivery is sent with, beside its media type.

    The bytes are whatever a document's author put there, so a browser is told
    to save them rather than render them, not to second-guess the declared
    media type, and -- should it render them anyway -- to treat them as a
    sandboxed document with no script, origin or navigation of its own.
    """
    return {
        "Content-Disposition": attachment_disposition(filename),
        "Content-Length": str(size),
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "sandbox",
    }


class SourceResponse(StreamingResponse):
    """Sends an opened source under its size, and closes it however sending ends."""

    def __init__(self, source: OpenedSource, *, filename: str, media_type: str) -> None:
        self._source = source
        try:
            super().__init__(
                iter(source),
                media_type=media_type,
                headers=delivery_headers(filename, source.size),
            )
        except BaseException:
            source.close()
            raise

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            # Not awaited: a cancelled request would be cancelled again at the await.
            self._source.close()

"""A stand-in for the ``ocrmypdf`` module, for tests that must not run the real tool."""

import types
from collections.abc import Callable


class InputFileError(Exception):
    """The tool's general complaint about the file it was given."""


class TaggedPDFError(InputFileError):
    """The tool's refusal of a tagged PDF; a kind of ``InputFileError`` there too."""


class PriorOcrFoundError(Exception):
    """The tool's refusal of a page that already carries text."""


def fake_ocrmypdf(ocr: Callable[..., object]) -> types.ModuleType:
    """A module whose ``ocr`` is the one given and whose exceptions are those above."""
    module = types.ModuleType("ocrmypdf")
    module.ocr = ocr
    module.exceptions = types.SimpleNamespace(
        InputFileError=InputFileError,
        TaggedPDFError=TaggedPDFError,
        PriorOcrFoundError=PriorOcrFoundError,
    )
    return module

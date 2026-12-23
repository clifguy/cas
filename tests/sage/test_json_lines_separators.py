"""A JSON Lines record ends at a line end, not at a separator inside a string.

JSON allows U+2028, U+2029 and U+0085 unescaped in a string, and common writers
leave them so.
"""

import json
from pathlib import Path

import pytest

from sage.source_adapters.structured_data_adapter import StructuredDataAdapter

_SEPARATORS = pytest.mark.parametrize("separator", ["\u2028", "\u2029", "\u0085"])
_LINE_ENDS = pytest.mark.parametrize("line_end", ["\n", "\r\n", "\r"], ids=["lf", "crlf", "cr"])


async def _text(path: Path, content: str) -> str:
    path.write_bytes(content.encode("utf-8"))
    return (await StructuredDataAdapter().project(path)).text


@_SEPARATORS
@_LINE_ENDS
async def test_separator_inside_a_string_stays_in_its_record(tmp_path, separator, line_end):
    records = [json.dumps({"t": f"a{separator}b", "n": n}, ensure_ascii=False) for n in range(2)]
    assert all(separator in record for record in records)
    text = await _text(tmp_path / "a.jsonl", line_end.join([*records, ""]))
    assert text == "\n\n".join(records) + "\n"


@_LINE_ENDS
async def test_blank_lines_and_line_ends_divide_records(tmp_path, line_end):
    records = ['{"n": 1}', '{"n": 2}', '{"n": 3}']
    content = line_end.join(["", records[0], "", "  ", records[1], records[2], ""])
    assert await _text(tmp_path / "a.jsonl", content) == "\n\n".join(records) + "\n"

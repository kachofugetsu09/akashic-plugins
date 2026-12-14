"""Tests for HTTP Byte-Range support on chat artifact downloads."""

from __future__ import annotations

import pytest

from plugins.akashic_clients.chat_api import _parse_single_byte_range


@pytest.mark.parametrize(
    ("header", "total", "expected"),
    [
        ("bytes=0-0", 10, (0, 0)),
        ("bytes=0-9", 10, (0, 9)),
        ("bytes=2-5", 10, (2, 5)),
        ("bytes=5-", 10, (5, 9)),
        ("bytes=0-999", 10, (0, 9)),
        ("bytes=-4", 10, (6, 9)),
        ("bytes=-999", 10, (0, 9)),
        ("bytes=10-12", 10, "unsatisfiable"),
        ("bytes=10-", 10, "unsatisfiable"),
        ("bytes=-0", 10, "unsatisfiable"),
        ("bytes=0-1", 0, "unsatisfiable"),
        ("bytes=5-2", 10, None),
        ("bytes=-", 10, None),
        ("bytes=0-1,2-3", 10, None),
        ("items=0-5", 10, None),
    ],
)
def test_parse_single_byte_range(
    header: str,
    total: int,
    expected: tuple[int, int] | str | None,
) -> None:
    assert _parse_single_byte_range(header, total) == expected

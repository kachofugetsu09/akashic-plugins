"""Tests for HTTP Byte-Range & conditional request support on chat artifact downloads."""

from __future__ import annotations

import pytest

from plugins.akashic_clients.chat_api import (
    _etag_matches_if_none_match,
    _if_range_allows_range,
    _parse_single_byte_range,
)


@pytest.mark.parametrize(
    ("header", "total", "expected"),
    [
        ("bytes=0-0", 10, (0, 0)),
        ("BYTES=0-9", 10, (0, 9)),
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
        (f"bytes={'9' * 5000}-", 10, None),
    ],
)
def test_parse_single_byte_range(
    header: str,
    total: int,
    expected: tuple[int, int] | str | None,
) -> None:
    assert _parse_single_byte_range(header, total) == expected


@pytest.mark.parametrize(
    ("header", "etag", "expected"),
    [
        ("", '"abc"', False),
        ('"abc"', '"abc"', True),
        ('W/"abc"', '"abc"', True),
        ('"other", W/"abc"', '"abc"', True),
        ("*", '"abc"', True),
        ('"other"', '"abc"', False),
    ],
)
def test_etag_matches_if_none_match(header: str, etag: str, expected: bool) -> None:
    assert _etag_matches_if_none_match(header, etag) is expected


@pytest.mark.parametrize(
    ("header", "etag", "expected"),
    [
        (None, '"abc"', True),
        ("", '"abc"', True),
        ('"abc"', '"abc"', True),
        ('W/"abc"', '"abc"', False),
        ('"other"', '"abc"', False),
        ("Wed, 21 Oct 2015 07:28:00 GMT", '"abc"', False),
    ],
)
def test_if_range_allows_range(header: str | None, etag: str, expected: bool) -> None:
    assert _if_range_allows_range(header, etag) is expected

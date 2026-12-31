"""本机和轻桥共享 JSONL 分页，只交付完整记录。"""

import os
from pathlib import Path
from typing import Any, BinaryIO

# 单条记录跨页时可扩展到此上限。经 Base64 编码后仍须小于轻桥的 32 MiB 帧。
_MAX_RECORD = 16 * 1024 * 1024


def _line_end(stream: BinaryIO, bound: int) -> int:
    """从 bound 向前找最后一个换行后的字节位置，最多回看一条记录。"""
    if bound:
        stream.seek(bound - 1)
        if stream.read(1) == b"\n":
            return bound
    cursor = bound
    while cursor:
        start = max(0, cursor - 64 * 1024, bound - _MAX_RECORD - 1)
        stream.seek(start)
        index = stream.read(cursor - start).rfind(b"\n")
        if index >= 0:
            return start + index + 1
        if bound - start > _MAX_RECORD:
            raise OverflowError("单条会话记录超过 16 MiB")
        cursor = start
    return 0


def read_records(path: str, limit: int, *, offset: int | None = None, before: int = -1, stamps: bool = False) -> dict[str, Any]:
    """有 offset 时顺读一页，否则逆读 before 之前的一页。未写完的末行留到下次。"""
    target = Path(path)
    if not target.is_file():
        positions = {"offset": 0} if offset is not None else {"start_offset": 0, "end_offset": 0, "has_older": False}
        return {"exists": False, "size": 0, **positions, "data": b""}
    with target.open("rb") as stream:
        size = os.fstat(stream.fileno()).st_size
        limit = min(limit, _MAX_RECORD)
        # 1. 普通顺读只读一页。第一条就跨页时补齐该条，绝不把游标停在行中。
        if offset is not None:
            start = min(max(0, offset), size)
            stream.seek(start)
            data = stream.read(min(max(0, limit), size - start))
            if data and b"\n" not in data and start + len(data) < size:
                data += stream.readline(min(size - start, _MAX_RECORD + 1) - len(data))
                if len(data) > _MAX_RECORD:
                    raise OverflowError("单条会话记录超过 16 MiB")
            data = data[: data.rfind(b"\n") + 1]
            end = start + len(data)
            extra = _cursors(stream, start, end) if stamps else {}
            return {"exists": True, "size": size, "offset": end, "data": data, **extra}

        # 2. 逆读先对齐末尾。多看一个字节，保留恰好从页首开始的完整记录。
        end = _line_end(stream, size if before < 0 else min(before, size))
        start = max(0, end - max(16 * 1024, limit))
        if not start:
            stream.seek(0)
            data = stream.read(end)
        else:
            stream.seek(start - 1)
            head = stream.read(end - start + 1)
            cut = head.find(b"\n")
            if cut < 0:
                raise OSError("会话记录在读取时发生变化")
            start += cut
            if start == end:
                start = _line_end(stream, end - 1)
                if end - start > _MAX_RECORD:
                    raise OverflowError("单条会话记录超过 16 MiB")
                stream.seek(start)
                data = stream.read(end - start)
            else:
                data = head[cut + 1:]
        if len(data) != end - start or (data and not data.endswith(b"\n")):
            raise OSError("会话记录在读取时发生变化")
        return {
            "exists": True, "size": size, "start_offset": start, "end_offset": end,
            "has_older": start > 0, "data": data, **(_cursors(stream, start, end) if stamps else {}),
        }


def _cursors(stream: BinaryIO, start: int, end: int) -> dict[str, str]:
    """Append-stable cursor. Detect replacement and truncate/regrow between polls."""
    import hashlib

    stat = os.fstat(stream.fileno())
    stream.seek(0)
    source = f"{stream.name}:{stat.st_dev}:{stat.st_ino}".encode()
    head = stream.read(512)

    def stamp(offset: int) -> str:
        position = max(0, offset - 512)
        stream.seek(position)
        tail = stream.read(offset - position)
        return hashlib.blake2s(source + str(offset).encode() + head[:offset] + tail, digest_size=16).hexdigest()

    cursor = stamp(end)
    return {"cursor": cursor, "previous": cursor if end == start else stamp(start)}


def _projection(line: bytes) -> bytes:
    """Keep structural outputs intact. Only shorten plain, non-structured text on the wire."""
    import json

    if len(line) < 4096:
        return line
    try:
        row = json.loads(line)
    except (ValueError, RecursionError):
        return line
    if not isinstance(row, dict):
        return line
    payload = row.get("payload")
    if row.get("type") == "response_item" and isinstance(payload, dict) and payload.get("type") == "function_call_output":
        value = payload.get("output")
        if (isinstance(value, str) and len(value) > 2048 and value[0].isalnum()
                and not value.startswith(("Script ", "Chunk ID:")) and "\x1b" not in value and "[akashic-" not in value):
            payload["output"] = value[:512] + "…"
            return json.dumps(row, ensure_ascii=False).encode() + b"\n"
    return line


def read_chat_block(path: str, *, before: int = -1, offset: int | None = None,
                    limit: int = 256 * 1024) -> dict[str, Any]:
    """Bounded transport for GUI reads. Lengths always refer to the original JSONL."""
    page = read_records(path, limit, before=before, offset=offset, stamps=True)
    if not page["exists"]:
        return page
    lines = page["data"].splitlines(keepends=True)
    lengths: dict[str, int] = {}
    for i, line in enumerate(lines):
        projected = _projection(line)
        if projected is not line:
            lengths[str(i)] = len(line)
            lines[i] = projected
    if lengths:
        page["data"] = b"".join(lines)
        page["lengths"] = lengths
    return page

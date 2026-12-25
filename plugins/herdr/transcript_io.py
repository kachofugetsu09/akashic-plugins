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


def read_records(path: str, limit: int, *, offset: int | None = None, before: int = -1) -> dict[str, Any]:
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
            return {"exists": True, "size": size, "offset": start + len(data), "data": data}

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
            "has_older": start > 0, "data": data,
        }

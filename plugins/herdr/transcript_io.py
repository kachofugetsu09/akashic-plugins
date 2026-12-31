"""本机和轻桥共享 JSONL 分页，只交付完整记录。"""

import hashlib
import json
import os
import re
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


# The bridge embeds this file verbatim. Only the display reader may substitute
# records. Raw reads still have the 16 MiB contract. Seals use raw fingerprints.
_CHUNK = 256 * 1024
_BLOCK = 2 * 1024 * 1024
# Do not rescan an unchanged, unfinished multi-MiB write on every WS heartbeat.
# All readers share only offsets, keyed by the exact file version.
_UNFINISHED: dict[tuple[int, ...], int] = {}
_PAYLOAD = re.compile(rb',\s*"payload"\s*:')


def _read_at(stream: BinaryIO, start: int, end: int) -> bytes:
    stream.seek(start)
    data = stream.read(end - start)
    if len(data) != end - start:
        raise OSError("会话记录在读取时发生变化")
    return data


def _previous_end(stream: BinaryIO, pos: int) -> int:
    while pos:
        start = max(0, pos - _CHUNK)
        index = _read_at(stream, start, pos).rfind(b"\n")
        if index >= 0:
            return start + index + 1
        pos = start
    return 0


def _next_end(stream: BinaryIO, pos: int, size: int) -> int | None:
    while pos < size:
        stop = min(size, pos + _CHUNK)
        index = _read_at(stream, pos, stop).find(b"\n")
        if index >= 0:
            return pos + index + 1
        pos = stop
    return None


def _encode_record(row: dict[str, Any]) -> bytes:
    return json.dumps(row, ensure_ascii=False, separators=(",", ":")).encode(errors="backslashreplace") + b"\n"


def _snapshot(prefix: bytes, start: int) -> bytes | None:
    # Recognise the Codex envelope only, never a nested event or quoted text.
    if b'"compacted"' not in prefix or not (match := _PAYLOAD.search(prefix)):
        return None
    try:
        header = json.loads(prefix[:match.start()] + b"}")
    except (ValueError, RecursionError):
        return None
    if not isinstance(header, dict) or header.get("type") != "compacted":
        return None
    timestamp = header.get("timestamp")
    return _encode_record({"type": "compacted", "timestamp": timestamp, "payload": {"id": f"compact:{start}"}})


def _without_audio(line: bytes) -> bytes:
    """Avoid decoding megabytes of base64 just to discard input_audio."""
    marker = b'"audio_url":"data:'
    parts: list[bytes] = []
    pos = 0
    while (key := line.find(marker, pos)) >= 0:
        start = key + len(marker)
        quote = line.find(b'"', start)
        if quote < 0 or line.find(b"\\", start, quote) >= 0:
            return line
        parts.append(line[pos:start])
        pos = quote
    return b"".join([*parts, line[pos:]]) if parts else line


def _projection(line: bytes, start: int) -> bytes:
    snapshot = _snapshot(line[:512], start)
    if snapshot:
        return snapshot
    if len(line) < 4096 or b'"payload"' not in line[:512]:
        return line
    try:
        source = _without_audio(line) if b'"custom_tool_call_output"' in line[:512] else line
        row = json.loads(source)
    except (ValueError, RecursionError):
        return line
    if not isinstance(row, dict) or not isinstance(payload := row.get("payload"), dict):
        return line
    if row.get("type") == "response_item" and payload.get("type") in ("function_call_output", "custom_tool_call_output"):
        value = payload.get("output")
        if isinstance(value, list):
            # The cell adapter consumes only text parts. Keep their order and
            # nested JSON (exit status, process id, errors and visual markers).
            parts = [p for p in value if not isinstance(p, dict) or p.get("type") not in ("input_audio", "input_image")]
            if len(parts) != len(value):
                payload["output"] = parts
                return _encode_record(row)
        if (isinstance(value, str) and len(value) > 2048 and value[0].isalnum()
                and not value.startswith(("Script ", "Chunk ID:")) and "\x1b" not in value and "[akashic-" not in value):
            payload["output"] = value[:750] + "…[已截断]…" + value[-750:]
            return _encode_record(row)
    if row.get("type") == "event_msg" and payload.get("type") == "item_completed":
        item = payload.get("item")
        if isinstance(item, dict) and item.get("type") == "CommandExecution":
            output = item.get("aggregated_output")
            if isinstance(output, str) and len(output) > 2048 and item.get("id"):
                item["aggregated_output"] = output[:750] + "…[已截断]…" + output[-750:]
                return _encode_record(row)
    return line


def _oversize(stream: BinaryIO, start: int, end: int) -> bytes:
    """Preserve the JSON envelope even when ids/status follow a huge string.

    Copy structure and short strings. Once a string crosses the preview limit,
    find its closing unescaped quote in chunks. Never splice partial escapes.
    Unrepresentable envelopes get a visible placeholder, not a dropped record.
    """
    out = bytearray()
    inside = escaped = False
    opened: int | None = None
    pos = start
    while pos < end and len(out) <= _CHUNK:
        data = _read_at(stream, pos, min(pos + _CHUNK, end))
        pos += len(data)
        i = 0
        while i < len(data):
            quote = data.find(b'"', i)
            stop = len(data) if quote < 0 else quote
            if not inside or opened is not None:
                out.extend(data[i:stop])
                if inside and opened is not None and len(out) - opened > 4096:
                    # Never retain a partial escape or UTF-8 sequence.
                    prefix = out[opened:opened + 2048].decode(errors="ignore")
                    prefix = re.sub(r"\\u[0-9a-fA-F]{0,3}$", "", prefix).rstrip("\\")
                    text = json.loads('"' + prefix + '"').encode(errors="replace").decode()
                    out[opened:] = json.dumps(text + "…[超大记录已截断]…").encode()[1:-1]
                    opened = None
            if inside:
                k = stop
                while k > i and data[k - 1] == 92:
                    k -= 1
                escaped = (escaped if k == i else False) ^ bool((stop - k) % 2)
            if quote < 0:
                break
            if not escaped:
                if inside and opened is None:
                    # Preserve the end of an excerpt and trailing cell JSON
                    # (exit_code, session_id, etc.) without retaining the body.
                    at = pos - len(data) + quote
                    suffix = _read_at(stream, at - 1536, at).decode(errors="ignore")
                    try:
                        text = json.loads('"' + suffix + '"').encode(errors="replace").decode()
                        out.extend(json.dumps(text).encode()[1:-1])
                    except ValueError:
                        pass
                inside = not inside
                out.append(34)
                opened = len(out)
            elif opened is not None:
                out.append(34)
            escaped = False
            i = quote + 1
    if len(out) > _CHUNK:
        return b""
    return bytes(out)


def _single(stream: BinaryIO, start: int, end: int) -> bytes:
    snapshot = _snapshot(_read_at(stream, start, min(end, start + 512)), start)
    if snapshot:
        return snapshot
    if end - start <= _MAX_RECORD:
        return _projection(_read_at(stream, start, end), start)
    try:
        line = _oversize(stream, start, end)
        if isinstance(json.loads(line), dict):
            return line
    except (ValueError, RecursionError):
        pass
    return b"{}\n"


def _reverse(stream: BinaryIO, end: int, budget: int) -> tuple[int, list[tuple[bytes, int]]]:
    """Read backwards by LF, retaining offsets rather than giant fragments.

    A normal tail gets a small first probe. On deeper reads batch multiple
    media-heavy records into the same RPC, stopping before a second giant.
    """
    batch: list[tuple[bytes, int]] = []
    retained = 0
    right = end
    pos = end - 1  # exclude the known final LF
    span = budget if budget <= _CHUNK else budget * 8
    while right and budget:
        left = max(0, pos - _CHUNK)
        data = _read_at(stream, left, pos)
        while right:
            index = data.rfind(b"\n", 0, pos - left)
            if index < 0 and left:
                pos = left
                break
            start = left + index + 1
            length = right - start
            if right - 1 <= left + len(data):
                line = _projection(data[index + 1:right - left - 1] + b"\n", start)
            else:
                line = _single(stream, start, right)
            if batch and retained + len(line) > budget:
                return right, batch[::-1]
            batch.append((line, length))
            retained += len(line)
            right = start
            pos = right - 1
            if retained >= budget or len(batch) >= 4096 or end - right >= span:
                return right, batch[::-1]
        if batch and end - pos >= span:
            break
    return right, batch[::-1]


def _forward(stream: BinaryIO, start: int, size: int, budget: int) -> tuple[int, list[tuple[bytes, int]]]:
    buf = _read_at(stream, start, min(start + budget, size))
    if buf and b"\n" not in buf:
        end = _next_end(stream, start + len(buf), size)
        return (end, [(_single(stream, start, end), end - start)]) if end else (start, [])
    batch: list[tuple[bytes, int]] = []
    pos = 0
    while len(batch) < 4096 and (index := buf.find(b"\n", pos)) >= 0:
        line = buf[pos:index + 1]
        batch.append((_projection(line, start + pos), len(line)))
        pos = index + 1
    return start + pos, batch


def read_chat_block(path: str, *, before: int = -1, offset: int | None = None,
                    limit: int = _CHUNK) -> dict[str, Any]:
    """Lengths, cursor fingerprints and seals always describe physical bytes."""
    target = Path(path)
    if not target.is_file():
        return read_records(path, 0, offset=offset, before=0)
    with target.open("rb") as stream:
        stat = os.fstat(stream.fileno())
        size = stat.st_size
        version = (stat.st_dev, stat.st_ino, size, stat.st_mtime_ns, stat.st_ctime_ns)
        incomplete = _UNFINISHED.get(version)
        budget = max(0, min(limit, _BLOCK))
        if offset is not None:
            start = min(max(offset, 0), size)
            invalid = bool(start and budget and _read_at(stream, start - 1, start) != b"\n")
            if invalid or start == incomplete:
                end, batch = start, []
            else:
                end, batch = _forward(stream, start, size, budget)
                if budget and start == end and size - start >= _CHUNK:
                    incomplete = start
            positions = {"offset": end, "misaligned": invalid}
        else:
            end = size if before < 0 else min(before, size)
            if end and _read_at(stream, end - 1, end) != b"\n":
                if end == size:
                    if incomplete is None:
                        incomplete = _previous_end(stream, end - 1)
                    end = incomplete
                else:
                    end = _previous_end(stream, end - 1)
            start, batch = _reverse(stream, end, budget)
            positions = {"start_offset": start, "end_offset": end, "has_older": bool(start)}
        if incomplete is not None and size - incomplete >= _CHUNK:
            if len(_UNFINISHED) >= 32:
                _UNFINISHED.clear()
            _UNFINISHED[version] = incomplete
        lengths = {str(i): length for i, (line, length) in enumerate(batch) if length != len(line)}
        if budget and end and not positions.get("misaligned") and _read_at(stream, end - 1, end) != b"\n":
            raise OSError("会话记录在读取时发生变化")
        # Pre-upgrade watches store a digest of the last 128 raw bytes of the last line.
        tail = _read_at(stream, max(0, end - 129), end)[:-1].rsplit(b"\n", 1)[-1]
        return {"exists": True, "size": size, **positions, "data": b"".join(line for line, _ in batch),
                "lengths": lengths, "stamp": hashlib.sha256(tail).hexdigest(), **_cursors(stream, start, end)}

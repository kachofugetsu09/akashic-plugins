"""Display windows use original byte positions even when the bridge sends previews."""
from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import AsyncIterator
from typing import Any

from .adapters import _agy_record, parse_transcript_chunk
from .protocol import HerdrError

Row = dict[str, Any]
Record = tuple[int, int, bytes]


def records(block: Row) -> list[Record]:
    position = block.get("start_offset", block.get("offset", 0))
    lines = block["data"].splitlines(keepends=True)
    lengths = block.get("lengths", {})
    if "start_offset" not in block:
        position -= sum(lengths.get(str(i), len(line)) for i, line in enumerate(lines))
    result: list[Record] = []
    for i, line in enumerate(lines):
        end = position + lengths.get(str(i), len(line))
        result.append((position, end, line))
        position = end
    return result


def _track_results(agent: str, line: bytes, unresolved: set[str]) -> None:
    """A new user input can arrive while an earlier call is still running.
    Walk back across that input if the result belongs to the previous turn."""
    if agent == "codex":
        if b'"call_id"' not in line:
            return
    elif agent == "claude":
        if b'"tool_use"' not in line and b'"tool_result"' not in line:
            return
    else:
        return
    try:
        record = json.loads(line)
    except (ValueError, RecursionError):
        return
    if not isinstance(record, dict):
        return
    if agent == "codex":
        payload = record.get("payload")
        if record.get("type") != "response_item" or not isinstance(payload, dict):
            return
        key = payload.get("call_id")
        if not isinstance(key, str) or not key:
            return
        if payload.get("type") in ("function_call_output", "custom_tool_call_output"):
            unresolved.add(key)
        elif payload.get("type") in ("function_call", "custom_tool_call", "local_shell_call"):
            unresolved.discard(key)
    else:
        message = record.get("message")
        parts = message.get("content") if isinstance(message, dict) else None
        if not isinstance(parts, list):
            return
        for part in reversed(parts):
            if not isinstance(part, dict):
                continue
            if part.get("type") == "tool_result" and part.get("tool_use_id"):
                unresolved.add(str(part["tool_use_id"]))
            elif part.get("type") == "tool_use":
                unresolved.discard(str(part.get("id")))


def _select(agent: str, block: Row, remaining: int, minimum: int | None,
            unresolved: set[str]) -> tuple[list[Record], int, int | None, bool]:
    lines = records(block)
    for index in range(len(lines) - 1, -1, -1):
        line = lines[index][2]
        if agent == "agy":
            record = _agy_record(line)
            if not record:
                continue
            step = record["step_index"]
            if minimum is not None and step >= minimum:
                lines[index] = (lines[index][0], lines[index][1], b"")
                continue
            minimum = step
        _track_results(agent, line, unresolved)
        # Count displayed calls, not their output records. The adapter also filters system
        # injections, task notifications and Claude user envelopes containing only results.
        if agent == "codex" and ((remaining <= 0 and b'"user"' not in line)
                                 or (b'"function_call_output"' in line and b'"message"' not in line)):
            continue
        rows = parse_transcript_chunk(agent, line, {}, full_map_override={})
        remaining -= len(rows)
        if remaining <= 0 and not unresolved and any(row["kind"] == "user" for row in rows):
            return lines[index:], remaining, minimum, True
    return lines, remaining, minimum, False


async def turn_page(client: Any, path: str, agent: str, before: int, limit: int, compact: bool) -> Row:
    """Walk disjoint blocks to the first real user input beyond the target."""
    chunks: list[list[Record]] = []
    retained = 0
    start = 0
    head: Row = {}
    previous = None
    # Agy may supersede old steps across a block boundary. Remember only
    # the byte offsets of superseded steps if a second pass is needed.
    discarded: set[int] = set()
    minimum = None
    # Keep the usual tail cheap. Amortise bridge round trips inside large turns.
    unresolved: set[str] = set()
    window = 256 * 1024
    while True:
        if compact:
            block = await client.chat_block(path, before=before, limit=window)
            window = min(window * 2, 2 * 1024 * 1024)
        else:
            block = await client.read_file_tail(path, before_offset=before, max_bytes=256 * 1024)
        if not head:
            head = {k: v for k, v in block.items() if k not in ("data", "lengths")}
        elif not compact and block["start_offset"] == before and block["end_offset"] > before:
            # Some older bridges repeat their last page at EOF. Only accept
            # a complete prefix, never silently keep an orphaned process.
            if chunks and chunks[-1] and any(row["kind"] == "user" for row in
                    parse_transcript_chunk(agent, chunks[-1][0][2], {}, full_map_override={})):
                break
            raise HerdrError("conflict", "历史游标没有前进")
        elif block["end_offset"] != before or (compact and block.get("cursor") != previous):
            raise HerdrError("conflict", "会话记录已变化，请重新读取")
        lines, limit, minimum, aligned = await asyncio.to_thread(_select, agent, block, limit, minimum, unresolved)
        previous = block.get("previous")
        if agent == "agy":
            discarded.update(begin for begin, _, line in lines if not line)
        retained += len(block["data"])
        if retained > 2 * 1024 * 1024:
            # No ever-growing raw buffer for a huge turn. Re-read this range forward
            # in bounded blocks after locating the boundary.
            chunks.clear()
        else:
            chunks.append(lines)
        start = lines[0][0] if lines else block["start_offset"]
        if aligned or not start or not block["has_older"] or before == start:
            break
        before = start
    return {**head, "start_offset": start, "has_older": start > 0,
            "discarded": discarded, "compact": compact,
            "records": [record for chunk in reversed(chunks) for record in chunk]}


async def display_blocks(client: Any, path: str, page: Row) -> AsyncIterator[list[Record]]:
    if page["records"]:
        yield page["records"]
        return
    offset = page["start_offset"]
    end = page["end_offset"]
    while offset < end:
        limit = min(1024 * 1024, end - offset)
        if page["compact"]:
            block = await client.chat_block(path, offset=offset, limit=limit)
        else:
            block = await client.read_file_slice(path, offset=offset, limit=limit)
        if not offset < block["offset"] <= end:
            raise HerdrError("conflict", "会话记录已变化")
        offset = block["offset"]
        if page["compact"] and block["offset"] == end and block.get("cursor") != page.get("cursor"):
            raise HerdrError("conflict", "会话记录已变化")
        yield [r for r in records(block) if r[0] not in page["discarded"]]


def parse_display(agent: str, lines: list[Record], pending: Row, settings: Row | None,
                  full_map: dict[int, Row] | None) -> list[Row]:
    """Keep call order while later records update the very same item."""
    rows: dict[str, Row] = {}
    if not lines:
        return parse_transcript_chunk(agent, b"", pending, settings=settings, full_map_override=full_map)
    for start, end, line in lines:
        if not line:
            continue
        for row in parse_transcript_chunk(agent, line, pending, settings=settings, full_map_override=full_map):
            if row.get("tool"):
                row.setdefault("_call", start)
                row["_last"] = start
                tool = row["tool"]
                row.pop("_short", None)
                value = tool.get("result") or ""
                if tool.get("done") and (len(line) < end - start or len(value) > 512) and not tool.get("visual"):
                    row["_short"] = True
                    tool["result"] = value[:160] + "…"
            rows[row["id"]] = row
    return list(rows.values())


def prepare_detail(agent: str, pending: Row, item_id: str, call: bytes, result: bytes) -> None:
    """Narrow a parallel planner call to one slot. A Codex wait returns under
    the wait id, even though its output belongs to the original exec cell."""
    if agent == "agy":
        fifo = pending.get("__agy_fifo__", {}).get("list", [])
        fifo[:] = [row for row in fifo if row["id"] == item_id]
    if agent == "codex" and b'"custom_tool_call"' in call and b'"function_call_output"' in result:
        try:
            origin = json.loads(call)["payload"]
            output = json.loads(result)["payload"]
            if origin["name"] == "exec" and output["type"] == "function_call_output":
                pending["__wait__:" + output["call_id"]] = {"call_id": origin["call_id"]}
        except (KeyError, TypeError, ValueError):
            return


def prune_completed(pending: Row) -> None:
    # Keep active processes, late Agy repairs and a short replay window for
    # repeated completion events. Closed tools live in the page, not the poller.
    if len(pending) < 128:
        return
    waiting = pending.get("__agy_last_step__", {}).get("waiting", {})
    late = {entry.get("tool_id") for entry in waiting.values()}
    completed = [key for key, row in pending.items()
                 if row.get("tool", {}).get("done") and row.get("id") not in late]
    for key in completed[:-64]:
        pending.pop(key)
    for key, row in list(pending.items()):
        if key.startswith("__cell__:") and not any(s in pending for s in row.get("sub_ids", ())):
            pending.pop(key)


def preview_rows(rows: list[Row]) -> list[Row]:
    result = []
    for row in rows:
        tool = row.get("tool")
        if not tool:
            result.append(row)
            continue
        item = {k: v for k, v in row.items() if not k.startswith("_")}
        if row.get("_short"):
            item["detail"] = [row["_call"], row["_last"]]
        item["tool"] = dict(tool)
        if "input" in tool:
            item["tool"]["input"] = dict(tool["input"])
        result.append(item)
    return result


def fold_rows(rows: list[Row], end: int, limit: int, cursor: str, skip: int = 0) -> list[Row]:
    """Fold the middle of long processes. Preserve prompts, tails and running calls."""
    def foldable(row: Row) -> bool:
        tool = row.get("tool") or {}
        return row["kind"] in ("assistant", "thinking") or bool(tool.get("done") and not (tool.get("visual") or tool.get("diff") or tool.get("task_summary")))

    def placeholder(start: int, stop: int) -> Row:
        identity = hashlib.blake2s(rows[start]["id"].encode(), digest_size=12).hexdigest()
        label = "工具步骤" if all(rows[i]["kind"] == "tool" for i in range(start, stop)) else "过程步骤"
        return {"kind": "notice", "id": "steps:" + identity,
                "text": f"展开 {stop - start} 个{label}", "step_count": stop - start,
                "steps": [end, limit, start, cursor]}

    result: list[Row] = []
    index = 0
    while index < len(rows):
        if not foldable(rows[index]):
            if not skip:
                result.append(rows[index])
            index += 1
            continue
        first = index
        while index < len(rows) and foldable(rows[index]):
            index += 1
        stop = index - 8
        if skip:
            if first + 8 <= skip < stop:
                page = rows[skip:min(stop, skip + 64)]
                if skip + 64 < stop:
                    page.append(placeholder(skip + 64, stop))
                return page
        elif index - first > 96:
            result.extend(rows[first:first + 8])
            result.append(placeholder(first + 8, stop))
            result.extend(rows[stop:index])
        else:
            result.extend(rows[first:index])
    if skip:
        raise HerdrError("conflict", "步骤记录已变化")
    return result

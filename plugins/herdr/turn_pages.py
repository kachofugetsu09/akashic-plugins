"""Display windows use original byte positions even when the bridge sends previews."""
from __future__ import annotations

import asyncio
import hashlib
import json
from typing import Any

from .adapters import _agy_record, _running_cell, parse_transcript_chunk
from .protocol import HerdrError
from .transcript_io import _MAX_RECORD

Row = dict[str, Any]
Record = tuple[int, int, bytes]


def records(block: Row) -> list[Record]:
    position = block.get("start_offset", block.get("offset", 0))
    lines = [line + b"\n" for line in block["data"].split(b"\n")[:-1]]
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
            if running := _running_cell(payload.get("output")):
                unresolved.discard("__running__:" + running)
            unresolved.add(key)
        elif payload.get("type") in ("function_call", "custom_tool_call", "local_shell_call"):
            if payload.get("name") == "wait" and key in unresolved:
                try:
                    args = json.loads(payload.get("arguments") or "{}")
                    if isinstance(args, dict) and args.get("cell_id"):
                        unresolved.add("__running__:" + str(args["cell_id"]))
                except (TypeError, ValueError):
                    pass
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


class _Window:
    """One backwards walk. Bytes on disk, projected bytes and visible rows
    have different costs. An orphan result may defer a cut, never cancel it.
    """

    def __init__(self, agent: str, limit: int, align: bool, floor: int) -> None:
        self.agent = agent
        self.remaining = limit
        self.align = align
        self.floor = floor
        self.minimum: int | None = None
        self.unresolved: set[str] = set()
        self.lines: list[Record] = []
        self.retained = 0
        self.visible = 0
        self.safe = 0
        # Derive the budget from the requested limit, so a fold can be
        # reconstructed at its original end even after eviction and appends.
        self.scale = 2 if limit >= 100 else 1

    def add(self, block: Row) -> bool:
        for start, end, line in reversed(records(block)):
            if start < self.floor:
                raise HerdrError("result_unavailable", "起始游标不在记录边界")
            if self.agent == "agy" and (step := _agy_record(line)):
                if self.minimum is not None and step["step_index"] >= self.minimum:
                    line = b""
                else:
                    self.minimum = step["step_index"]
            self.lines.append((start, end, line))
            self.retained += len(line)
            _track_results(self.agent, line, self.unresolved)
            # Count only displayable events. Tool results update the original
            # call and system injections are filtered by the adapter.
            if self.agent == "codex" and b'"function_call_output"' in line[:512] and b'"message"' not in line:
                rows = []
            else:
                rows = parse_transcript_chunk(self.agent, line, {}, full_map_override={})
            self.visible += len(rows)
            self.remaining -= sum(row["kind"] not in ("notice", "thinking") for row in rows)
            if not self.unresolved and self.remaining <= 0:
                self.safe = len(self.lines)
            if start == self.floor:
                return True
            if self.remaining <= 0 and not self.unresolved and (
                not self.align or any(row["kind"] == "user" for row in rows)
            ):
                return True
            if self.visible >= 320 * self.scale and not self.unresolved:
                return True
            if (self.visible >= 400 * self.scale or len(self.lines) >= 8192 * self.scale
                    or self.retained >= 4 * 1024 * 1024 * self.scale
                    or self.lines[0][1] - start >= 128 * 1024 * 1024 * self.scale):
                return True
        return False


async def turn_page(client: Any, path: str, agent: str, before: int, limit: int, *,
                    align: bool = True, floor: int = 0, wanted: set[str] | None = None) -> Row:
    """Select a contiguous suffix without replaying it or reading past a seal."""
    selection = _Window(agent, limit, align, floor)
    selection.unresolved.update(wanted or ())
    head: Row = {}
    previous = None
    window = 0 if before == floor else 256 * 1024
    for _ in range(64 * selection.scale):
        block = await client.chat_block(path, before=before, limit=window)
        if not head:
            head = {k: v for k, v in block.items() if k not in ("data", "lengths")}
            if before >= 0 and block["end_offset"] != before:
                raise HerdrError("conflict", "会话游标已失效")
            if block["end_offset"] <= floor:
                break
        elif block["end_offset"] != before or block.get("cursor") != previous:
            raise HerdrError("conflict", "会话记录已变化，请重新读取")
        if block["start_offset"] >= block["end_offset"]:
            raise HerdrError("conflict", "历史游标没有前进")
        if await asyncio.to_thread(selection.add, block):
            break
        before = block["start_offset"]
        previous = block.get("previous")
        window = min(window * 2, 2 * 1024 * 1024)
    # Prefer a complete group if at least half of the scanned records fit.
    # Otherwise deliver the orphan explicitly and keep the byte range contiguous.
    if selection.unresolved and selection.safe * 2 >= len(selection.lines) and selection.safe:
        del selection.lines[selection.safe:]
        selection.unresolved.clear()
    selection.lines.reverse()
    start = selection.lines[0][0] if selection.lines else head["end_offset"]
    return {**head, "start_offset": start, "has_older": start > floor, "records": selection.lines, "unresolved": selection.unresolved}


def missing_calls(agent: str, lines: list[Record], pending: Row) -> set[str]:
    """Recover just the calls needed by this delta, including after a cold poll."""
    missing: set[str] = set()
    for _, _, line in reversed(lines):
        _track_results(agent, line, missing)
    return {key for key in missing if key not in pending and "__cell__:" + key not in pending
            and "__wait__:" + key not in pending}


def seed_results(pending: Row, missing: set[str]) -> None:
    # The hard boundary can fall inside one very long parallel operation.
    # Keep its terminal event visible and bind it by tool id on prepend.
    for key in missing:
        if key.startswith("__running__:"):
            continue
        pending[key] = {"id": "result:" + key, "kind": "tool", "orphan": True,
                        "tool": {"id": key, "name": "tool", "summary": "更早调用的结果", "input": {}, "done": False}}


def parse_display(agent: str, lines: list[Record], pending: Row, settings: Row | None,
                  full_map: dict[int, Row] | None, compact: bool) -> list[Row]:
    """Keep call order while later records update the very same item."""
    rows: dict[str, Row] = {}
    if not lines:
        return parse_transcript_chunk(agent, b"", pending, settings=settings, full_map_override=full_map)
    for start, end, line in lines:
        if not line:
            continue
        parsed = parse_transcript_chunk(agent, line, pending, settings=settings, full_map_override=full_map)
        oversized = end - start > _MAX_RECORD and not line.startswith(b'{"type":"compacted",')
        if oversized and not parsed:
            notice: Row = {"kind": "notice", "id": f"oversize:{start}", "_end": end, "_oversized": True,
                           "text": "单条记录超过 16 MiB，内容可能不完整，请查看源日志"}
            rows[notice["id"]] = notice
        for row in parsed:
            if oversized:
                row["_oversized"] = True
                label = "（单条记录超过 16 MiB，内容已截断）"
                if tool := row.get("tool"):
                    tool["summary"] = (tool.get("summary") or tool["name"]) + label
                elif label not in row.get("text", ""):
                    row["text"] = row.get("text", "") + label
            if not compact:
                row["_end"] = end
            if row.get("tool"):
                row.setdefault("_call", start)
                row["_last"] = start
                tool = row["tool"]
                row.pop("_short", None)
                value = tool.get("result") or ""
                if (compact and not row.get("_oversized") and tool.get("done")
                        and len(value) > 512 and not tool.get("visual")):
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
            result.append({k: v for k, v in row.items() if not k.startswith("_")})
            continue
        item = {k: v for k, v in row.items() if not k.startswith("_")}
        if not tool.get("done") and not row.get("_oversized"):
            item["call_offset"] = row.get("_call")
        if row.get("orphan") and not row.get("_oversized"):
            item["result_offset"] = row.get("_last")
        elif row.get("_short"):
            item["detail"] = [row["_call"], row["_last"]]
        item["tool"] = dict(tool)
        if "input" in tool:
            item["tool"]["input"] = dict(tool["input"])
        result.append(item)
    return result


def fold_rows(rows: list[Row], end: int, limit: int, cursor: str, skip: int = 0) -> list[Row]:
    """Fold the middle of long processes. Preserve prompts, tails and running calls."""
    last_reply = next((row for row in reversed(rows) if row["kind"] == "assistant"), None)

    def foldable(row: Row) -> bool:
        if row is last_reply or row.get("orphan"):
            return False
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

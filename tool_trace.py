"""从当前回合 Ledger 消息实时提取工具调用与回执，按 Memoh 风格格式化并以 Claude 最近 3 步折叠规则呈现。"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal, cast

from plugins.ledger.contract import (
    CallRef,
    ContentPart,
    Control,
    Input,
    Message,
    MessageCatalog,
    Output,
    ToolCall,
    ToolResult,
)

ToolStepStatus = Literal["running", "completed", "failed"]

_MAX_VISIBLE_STEPS = 3
_PAGE_SIZE = 64
_MAX_SCAN_PAGES = 8


@dataclass(slots=True)
class ToolStepView:
    call_key: CallRef
    name: str
    summary: str
    status: ToolStepStatus = "running"
    result_note: str = ""


def _trunc(text: str, limit: int = 44) -> str:
    clean = " ".join(text.strip().split())
    if len(clean) <= limit:
        return clean
    return clean[: max(1, limit - 1)].rstrip() + "…"


def _as_dict(raw: object) -> Mapping[str, object]:
    if isinstance(raw, Mapping):
        return cast(Mapping[str, object], raw)
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, Mapping):
                return cast(Mapping[str, object], parsed)
        except (ValueError, TypeError):
            pass
    return {}


def _unwrap_tool_call(name: str, args: Mapping[str, object]) -> tuple[str, Mapping[str, object]]:
    clean_name = name.strip()
    if clean_name == "tool_call":
        inner_name = str(args.get("name", "") or "").strip()
        inner_args = _as_dict(args.get("arguments"))
        if inner_name:
            return inner_name, inner_args
    return clean_name, args


def _clean_binding_name(binding_id: str) -> str:
    raw = binding_id.strip()
    for sep in (":", "/", "."):
        if sep in raw:
            raw = raw.rsplit(sep, 1)[-1]
    return raw or "tool"


def summarize_tool_input(name: str, args: Mapping[str, object]) -> tuple[str, str]:
    real_name, real_args = _unwrap_tool_call(name, args)
    lower = real_name.lower()

    if lower in {"shell", "exec", "bash"}:
        desc = str(real_args.get("description", "") or "").strip()
        cmd = str(real_args.get("command", "") or real_args.get("cmd", "") or "").strip()
        first_cmd = cmd.splitlines()[0].strip() if cmd else ""
        if desc and first_cmd:
            return real_name, f"{_trunc(desc, 20)} ($ {_trunc(first_cmd, 26)})"
        if first_cmd:
            return real_name, f"$ {_trunc(first_cmd, 38)}"
        if desc:
            return real_name, _trunc(desc, 38)
        return real_name, ""

    if lower in {"read_file", "read", "write_file", "write", "edit_file", "edit", "list_dir", "list"}:
        path = str(
            real_args.get("path", "")
            or real_args.get("file_path", "")
            or real_args.get("filepath", "")
            or ""
        ).strip()
        short_path = _trunc(path, 38) if path else "."
        offset = real_args.get("offset")
        limit = real_args.get("limit")
        if lower in {"read_file", "read"} and isinstance(limit, int):
            start = int(offset) if isinstance(offset, int) else 0
            return real_name, f"{short_path} ({start}..{start + limit})"
        return real_name, short_path

    if lower == "web_search":
        q = str(real_args.get("query", "") or "").strip()
        return real_name, f'"{_trunc(q, 36)}"' if q else ""

    if lower == "web_fetch":
        url = str(real_args.get("url", "") or "").strip()
        return real_name, _trunc(url, 40)

    if lower == "load_skill":
        sk = str(real_args.get("skill", "") or "").strip()
        return real_name, sk

    if lower == "load_tools":
        pl = str(real_args.get("plugin", "") or "").strip()
        return real_name, pl

    if lower == "delegate_codex":
        lbl = str(real_args.get("label", "") or real_args.get("task", "") or "").strip()
        return real_name, _trunc(lbl, 38)

    for key in ("query", "path", "url", "title", "skill", "plugin", "session_id", "id", "prompt"):
        val = real_args.get(key)
        if isinstance(val, str) and val.strip():
            return real_name, _trunc(val, 36)
    return real_name, ""


def _summarize_tool_result(tool_name: str, body: ToolResult) -> tuple[ToolStepStatus, str]:
    status: ToolStepStatus = (
        "failed" if body.outcome in {"error", "denied"} else "completed"
    )
    raw_text = ""
    for part in body.parts:
        if isinstance(part, ContentPart) and isinstance(part.value, str) and part.value.strip():
            raw_text = part.value.strip()
            break
    if not raw_text:
        return status, "失败" if status == "failed" else ""

    parsed = _as_dict(raw_text)
    lower = tool_name.lower()
    if status == "failed":
        err = str(parsed.get("error", "") or raw_text.splitlines()[0]).strip()
        return "failed", _trunc(err, 26)

    if lower in {"shell", "exec", "bash"} and parsed:
        exit_code = parsed.get("exit_code")
        if isinstance(exit_code, int):
            return ("failed" if exit_code != 0 else "completed"), f"exit={exit_code}"

    if lower in {"read_file", "read"}:
        line_count = len(raw_text.splitlines())
        if line_count > 0:
            return "completed", f"{line_count} 行"

    if lower == "web_search" and parsed:
        res_str = str(parsed.get("result", "") or "")
        hits = res_str.count("Title:")
        if hits > 0:
            return "completed", f"{hits} 条结果"

    return "completed", ""


@dataclass(frozen=True, slots=True)
class TurnTraceSnapshot:
    preamble_texts: tuple[str, ...]
    steps: tuple[ToolStepView, ...]
    turn_settled: bool = False


def current_catalog_head(catalog: MessageCatalog | None, session_id: str) -> int:
    if catalog is None:
        return -1
    try:
        return int(catalog.reader(session_id).head())
    except Exception:
        return -1


def has_terminal_event_since(
    catalog: MessageCatalog | None,
    session_id: str,
    since_seq: int,
) -> bool:
    if catalog is None:
        return False
    try:
        reader = catalog.reader(session_id)
        head = reader.head()
        if head <= since_seq:
            return False
        cursor = since_seq
        while cursor < head:
            batch = reader.read(after_seq=cursor, limit=_PAGE_SIZE)
            if not batch:
                break
            for msg in batch:
                body = msg.body
                if isinstance(body, Output) and body.finish != "continue":
                    return True
                if isinstance(body, Control) and body.action in {"pause", "abandon"}:
                    return True
                cursor = max(cursor, msg.seq)
            if len(batch) < _PAGE_SIZE:
                break
        return False
    except Exception:
        return False


def _collect_turn_messages(reader: object, head: int) -> list[Message]:
    read_fn = getattr(reader, "read")
    collected_pages: list[list[Message]] = []
    upper = head
    for _ in range(_MAX_SCAN_PAGES):
        if upper < 0:
            break
        start_after = max(-1, upper - _PAGE_SIZE)
        page = list(cast(tuple[Message, ...], read_fn(after_seq=start_after, limit=_PAGE_SIZE + 1)))
        page = [m for m in page if m.seq <= upper]
        if not page:
            break
        slice_idx: int | None = None
        for idx in range(len(page) - 1, -1, -1):
            body = page[idx].body
            if isinstance(body, Input) or (
                isinstance(body, Control) and body.action in {"abandon", "pause"}
            ):
                slice_idx = idx
                break
        if slice_idx is not None:
            collected_pages.append(page[slice_idx:])
            break
        collected_pages.append(page)
        upper = page[0].seq - 1
        if start_after < 0:
            break

    collected_pages.reverse()
    out: list[Message] = []
    for p in collected_pages:
        out.extend(p)
    return out


def read_current_turn_trace(
    catalog: MessageCatalog | None,
    session_id: str,
) -> TurnTraceSnapshot:
    if catalog is None:
        return TurnTraceSnapshot((), (), False)
    try:
        reader = catalog.reader(session_id)
        head = reader.head()
        if head < 0:
            return TurnTraceSnapshot((), (), False)
        turn_messages = _collect_turn_messages(reader, head)
    except Exception:
        return TurnTraceSnapshot((), (), False)

    preambles: list[str] = []
    steps: list[ToolStepView] = []
    by_ref: dict[CallRef, ToolStepView] = {}
    settled = False

    for idx_msg, msg in enumerate(turn_messages):
        body = msg.body
        if idx_msg > 0 and isinstance(body, Control) and body.action in {"abandon", "pause"}:
            settled = True
            break
        if isinstance(body, Output):
            if body.finish != "continue":
                settled = True
                break
            wire_map: Mapping[str, object] = {}
            for part in body.parts:
                if isinstance(part, ContentPart) and part.kind == "model.facts":
                    facts = _as_dict(part.value)
                    wire_map = _as_dict(facts.get("wire_tool_calls"))
            for idx, part in enumerate(body.parts):
                if isinstance(part, ContentPart) and part.kind == "text":
                    txt = str(part.value or "").strip()
                    if txt:
                        preambles.append(txt)
                elif isinstance(part, ToolCall):
                    wire = _as_dict(wire_map.get(str(idx)))
                    raw_name = str(wire.get("name", "") or "").strip() or _clean_binding_name(
                        part.binding_id
                    )
                    raw_args = (
                        _as_dict(wire.get("arguments"))
                        if "arguments" in wire
                        else _as_dict(part.arguments)
                    )
                    disp_name, disp_summary = summarize_tool_input(raw_name, raw_args)
                    ref = CallRef(msg.message_id, idx)
                    step = ToolStepView(
                        call_key=ref,
                        name=disp_name,
                        summary=disp_summary,
                        status="running",
                    )
                    steps.append(step)
                    by_ref[ref] = step
        elif isinstance(body, ToolResult):
            step = by_ref.get(body.call_ref)
            if step is not None:
                st, note = _summarize_tool_result(step.name, body)
                step.status = st
                step.result_note = note

    return TurnTraceSnapshot(tuple(preambles), tuple(steps), settled)


def format_tool_trace_block(
    trace: TurnTraceSnapshot,
    *,
    answering: bool,
) -> str:
    steps = trace.steps
    if not steps:
        return ""
    meaningful = tuple(s for s in steps if s.name != "load_tools")
    display_steps = meaningful or steps

    any_running = any(s.status == "running" for s in steps)
    if answering and not any_running:
        unique_names: list[str] = []
        for s in display_steps:
            if s.name not in unique_names:
                unique_names.append(s.name)
        joined = "、".join(unique_names[:3])
        if len(unique_names) > 3:
            joined += " 等"
        return f"[已调用 {len(display_steps)} 步工具：{joined}]"

    lines: list[str] = []
    if len(display_steps) > _MAX_VISIBLE_STEPS:
        folded = len(display_steps) - _MAX_VISIBLE_STEPS
        lines.append(f"· 前 {folded} 步工具已完成")
        visible = display_steps[-_MAX_VISIBLE_STEPS:]
    else:
        visible = display_steps

    for s in visible:
        mark = (
            "▸"
            if s.status == "running"
            else ("✕" if s.status == "failed" else "✓")
        )
        head = f"{mark} {s.name}"
        if s.summary:
            head += f" · {s.summary}"
        if s.result_note and s.status != "running":
            head += f" ({s.result_note})"
        lines.append(head)
    return "\n".join(lines)

"""Akashic 跨会话只读目录索引与去噪骨架提取。

坚持「只给目录指针、不往 prompt 塞全文」：
- 经 MESSAGE_CATALOG 只读列出非主会话的近期用户对话，硬过滤 learning=excluded（无记忆项目）、
  非 listed、已删除与后台内部会话；
- 按需读取单个会话时只留首条目标与近期人话，剥离系统/技能注入块并跳过工具流与中间输出。
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta
from typing import Any

from core.common.file_io import run_file_io

from plugins.ledger.contract import (
    ContentPart,
    Input,
    Message,
    MessageCatalog,
    MessageReader,
    Output,
    SessionEntry,
    is_user_input,
)

from .events import clip

_INTERNAL_PREFIXES: tuple[str, ...] = (
    "programmatic:",
    "scheduler:",
    "github-watch:",
    "mail-watch:",
    "subagent:",
    "cli:",
)

_SYSTEM_TAG_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"<system-reminder\b[^>]*>.*?</system-reminder>", re.IGNORECASE | re.DOTALL),
    re.compile(r"<skill\b[^>]*>.*?</skill>", re.IGNORECASE | re.DOTALL),
    re.compile(r"<user_instructions\b[^>]*>.*?</user_instructions>", re.IGNORECASE | re.DOTALL),
    re.compile(r"<environment_context\b[^>]*>.*?</environment_context>", re.IGNORECASE | re.DOTALL),
)
_UNCLOSED_TAG_RE = re.compile(r"<(?:system-reminder|skill|user_instructions|environment_context)\b[^>]*>.*$", re.IGNORECASE | re.DOTALL)
_MULTI_BLANK_RE = re.compile(r"\n{3,}")


def _is_internal_session(session_id: str) -> bool:
    return any(session_id.startswith(prefix) for prefix in _INTERNAL_PREFIXES)


def _clean_text(raw: str) -> str:
    text = str(raw or "")
    for pat in _SYSTEM_TAG_PATTERNS:
        text = pat.sub("", text)
    text = _UNCLOSED_TAG_RE.sub("", text)
    text = _MULTI_BLANK_RE.sub("\n\n", text).strip()
    return text


def _message_text(message: Message | None) -> str:
    if message is None:
        return ""
    body = message.body
    if not isinstance(body, (Input, Output)):
        return ""
    parts = [str(part.value) for part in body.parts if isinstance(part, ContentPart) and part.kind == "text"]
    return _clean_text("\n".join(parts))


def _scope_value(entry_or_attrs: Any, dimension: str) -> str:
    attrs = getattr(entry_or_attrs, "attributes", entry_or_attrs)
    scope = getattr(attrs, "scope", ()) or ()
    for name, value in scope:
        if name == dimension:
            return str(value)
    return ""


def _derive_title(entry: SessionEntry) -> str:
    if entry.title and entry.title.strip():
        return clip(entry.title.strip(), 100)
    first = _message_text(entry.first_message)
    if first:
        first_line = next((ln.strip() for ln in first.splitlines() if ln.strip()), "")
        if first_line:
            return clip(first_line, 80)
    return "(无标题)"


def list_akashic_sessions(
    catalog: MessageCatalog,
    now: datetime,
    *,
    exclude_session: str = "",
    hours: float = 72.0,
    limit: int = 20,
) -> dict[str, Any]:
    """同步遍历 MESSAGE_CATALOG，返回近期可学习（非无记忆/非后台/非主会话）的轻量会话目录。"""
    cutoff = now - timedelta(hours=hours) if hours > 0 else None
    items: list[dict[str, Any]] = []
    filtered = {"target": 0, "internal": 0, "excluded_learning": 0, "stale": 0}
    cursor: tuple[str, str] | None = None

    for _ in range(10):
        page = catalog.sessions(visibility="listed", after=cursor, limit=100)
        reached_stale = False
        for entry in page.items:
            sid = entry.session_id
            if exclude_session and sid == exclude_session:
                filtered["target"] += 1
                continue
            if _is_internal_session(sid):
                filtered["internal"] += 1
                continue
            if entry.attributes.learning != "eligible":
                filtered["excluded_learning"] += 1
                continue
            updated = entry.updated_at.astimezone(now.tzinfo)
            if cutoff is not None and updated < cutoff:
                filtered["stale"] += 1
                reached_stale = True
                continue
            project = _scope_value(entry, "project")
            items.append(
                {
                    "session_id": sid,
                    "title": _derive_title(entry),
                    "project": project,
                    "updated_at": updated.isoformat(timespec="seconds"),
                    "message_count": int(entry.message_count),
                }
            )
            if len(items) >= max(1, limit):
                break
        if len(items) >= max(1, limit) or reached_stale or page.next_cursor is None:
            break
        cursor = page.next_cursor

    return {"sessions": items, "filtered_out": filtered}


def _collect_dialog_turns(reader: MessageReader, *, scan: int = 400) -> tuple[list[tuple[datetime, str, str]], int]:
    """从会话尾部提取纯人话对话（跳过工具调用与中间 continue 输出），同时统计跳过的工具/过程消息数。"""
    turns: list[tuple[datetime, str, str]] = []
    skipped_non_dialog = 0
    page = reader.read_tail(limit=100)
    seen = 0
    while True:
        for message in reversed(page.messages):
            seen += 1
            body = message.body
            if not isinstance(body, (Input, Output)):
                skipped_non_dialog += 1
                continue
            text = _message_text(message)
            if not text:
                skipped_non_dialog += 1
                continue
            if is_user_input(message):
                turns.append((message.recorded_at, "user", text))
            elif isinstance(body, Output) and body.finish != "continue":
                turns.append((message.recorded_at, "assistant", text))
            else:
                skipped_non_dialog += 1
        if not page.has_more or seen >= scan:
            break
        page = reader.read_tail(before_seq=page.messages[0].seq, through_seq=page.through_seq, limit=100)
    turns.reverse()
    return turns, skipped_non_dialog


def read_akashic_session_digest(
    catalog: MessageCatalog,
    session_id: str,
    now: datetime,
    *,
    max_turns: int = 12,
    max_chars: int = 3500,
) -> dict[str, Any]:
    """按需读取单个 Akashic 会话的去噪人话骨架（强制复验 learning=eligible 与未删除边界）。"""
    sid = session_id.strip()
    if not sid:
        raise ValueError("session_id 不能为空")
    if _is_internal_session(sid):
        raise ValueError(f"会话 {sid} 属于内部系统会话，不允许经跨会话工具读取")
    if not catalog.exists(sid):
        raise ValueError(f"未找到会话：{sid}")

    reader = catalog.reader(sid)
    if reader.deleted:
        raise ValueError(f"会话 {sid} 已删除")
    attrs = reader.attributes
    if attrs.visibility != "listed" or attrs.learning != "eligible":
        raise ValueError(f"会话 {sid} 属于无记忆或非公开会话（learning={attrs.learning}），已拒绝读取")

    title = (reader.title or "").strip()
    project = _scope_value(attrs, "project")
    turns, skipped = _collect_dialog_turns(reader)

    # 额外读取开头第一条用户消息作为目标锚点（防长会话只看尾窗丢掉开头目标）
    head_user: tuple[datetime, str, str] | None = None
    try:
        head_messages = reader.read(after_seq=-1, limit=12)
        for msg in head_messages:
            if is_user_input(msg):
                txt = _message_text(msg)
                if txt:
                    head_user = (msg.recorded_at, "user", txt)
                    break
    except (KeyError, OSError, RuntimeError, ValueError):
        head_user = None

    if not turns and head_user is not None:
        turns = [head_user]

    lines: list[str] = []
    used_head_anchor = False
    if not turns:
        digest = "（该会话暂无可提取的人话正文）"
        kept_turns = 0
    else:
        max_t = max(2, max_turns)
        tail_slice = turns[-max_t:]
        selected: list[tuple[datetime, str, str] | None] = []
        if head_user is not None and (not tail_slice or head_user[0] < tail_slice[0][0]):
            selected.append(head_user)
            selected.append(None)  # 省略分隔
            used_head_anchor = True
        selected.extend(tail_slice)

        rendered: list[str] = []
        for item in selected:
            if item is None:
                rendered.append("……（中间对话已略）……")
                continue
            at, role, text = item
            stamp = f"{at.astimezone(now.tzinfo):%m-%d %H:%M}"
            if role == "user":
                rendered.append(f"[{stamp}] 用户：{clip(text, 420)}")
            else:
                rendered.append(f"[{stamp}] 助手：{clip(text, 520)}")

        budget = max(400, max_chars)
        head_reserved: list[str] = []
        tail_candidates = rendered
        if used_head_anchor and len(rendered) > 2 and len(rendered[0]) + 60 < budget:
            head_reserved.append(rendered[0])
            budget -= len(rendered[0]) + 1
            tail_candidates = rendered[1:]

        tail_kept: list[str] = []
        used = 0
        for ln in reversed(tail_candidates):
            if used + len(ln) + 1 > budget:
                if not tail_kept and len(ln) > budget:
                    tail_kept.append(clip(ln, budget))
                break
            tail_kept.append(ln)
            used += len(ln) + 1
        tail_kept.reverse()
        if head_reserved and tail_kept and len(tail_kept) < len(tail_candidates) and not tail_kept[0].startswith("……（"):
            head_reserved.append("……（中间对话已略）……")
        lines = [*head_reserved, *tail_kept]
        digest = "\n".join(lines)
        kept_turns = sum(1 for ln in lines if "用户：" in ln or "助手：" in ln)

    return {
        "session_id": sid,
        "title": title or (clip(head_user[2].splitlines()[0], 80) if head_user else "(无标题)"),
        "project": project,
        "digest": digest,
        "digest_chars": len(digest),
        "kept_turn_count": kept_turns,
        "skipped_non_dialog_messages": skipped,
        "used_head_anchor": used_head_anchor,
    }


class SessionExplorer:
    """封装 Akashic 其他可学习会话的只读按需查阅入口。"""

    def __init__(
        self,
        catalog: MessageCatalog,
        target_session: str,
    ) -> None:
        self._catalog = catalog
        self._target = target_session

    async def list_sessions(
        self,
        now: datetime,
        *,
        hours: float = 72.0,
        limit: int = 20,
    ) -> dict[str, Any]:
        ak = await run_file_io(
            lambda: list_akashic_sessions(
                self._catalog,
                now,
                exclude_session=self._target,
                hours=hours,
                limit=limit,
            )
        )
        return {
            "hours": hours,
            "sessions": ak["sessions"],
            "filtered_out": ak["filtered_out"],
        }

    async def read_session(
        self,
        now: datetime,
        *,
        session_id: str,
        max_turns: int = 12,
        max_chars: int = 3500,
    ) -> dict[str, Any]:
        return await run_file_io(
            lambda: read_akashic_session_digest(
                self._catalog,
                session_id,
                now,
                max_turns=max_turns,
                max_chars=max_chars,
            )
        )

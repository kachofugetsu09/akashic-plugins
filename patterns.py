"""行为规律本（watch/patterns.md）的轻量解析、面板摘要与按优先级上下文裁剪。"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
import json
import re
from typing import cast

PATTERNS_FILE = "patterns.md"

_DATE_RE = re.compile(r"\b(\d{4}-\d{2}-\d{2})\b")
_PATTERN_HEAD_RE = re.compile(r"^##\s+(P\d{3,})\s*(?:[:：\-—|｜]\s*|\s+)(.+?)\s*$")
_FIELD_RE = re.compile(
    r"^-\s*(?:\*\*)?(状态|类型|更新|复验|适用|证据|限制|反例|竞争解释|可改变的判断|判断影响|下次验证|证据索引)(?:\*\*)?\s*[：:]\s*(.*)$"
)
_STATUS_NORMALIZE = {
    "候选": "候选",
    "初步支持": "初步支持",
    "初步成立": "初步支持",
    "多次复现": "多次复现",
    "受质疑": "受质疑",
}


@dataclass(frozen=True, slots=True)
class PatternEntry:
    id: str
    title: str
    status: str = "候选"
    kind: str = "行为关联"
    updated: str = ""
    recheck: str = ""
    scope: str = ""
    evidence: str = ""
    limits: str = ""
    counterexample: str = ""
    alternatives: str = ""
    impact: str = ""
    next_check: str = ""
    evidence_ref: str = ""

    def _days_left(self, today: date) -> int | None:
        if not self.recheck:
            return None
        try:
            return (date.fromisoformat(self.recheck) - today).days
        except ValueError:
            return None

    def to_summary_dict(self, today: date) -> dict[str, object]:
        return {
            "id": self.id[:40],
            "title": _clip_text(self.title, 240),
            "status": _clip_text(self.status, 40),
            "kind": _clip_text(self.kind, 40),
            "updated": self.updated[:20],
            "recheck": self.recheck[:20],
            "days_left": self._days_left(today),
        }

    def to_panel_dict(self, today: date) -> dict[str, object]:
        return {
            "id": self.id,
            "title": self.title,
            "status": self.status,
            "kind": self.kind,
            "updated": self.updated,
            "recheck": self.recheck,
            "days_left": self._days_left(today),
            "scope": self.scope,
            "evidence": self.evidence,
            "limits": self.limits,
            "counterexample": self.counterexample,
            "alternatives": self.alternatives,
            "impact": self.impact,
            "next_check": self.next_check,
            "evidence_ref": self.evidence_ref,
        }


def _clip_text(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)].rstrip() + "…" if limit > 1 else text[:limit]


def _json_bytes(value: object) -> int:
    return len(
        json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
    )


def _trim_str_to_json_budget(text: str, max_json_bytes: int, suffix: str = "…（内容过长，完整原文见 watch/patterns.md）") -> str:
    if _json_bytes(text) <= max_json_bytes:
        return text
    if max_json_bytes <= _json_bytes(suffix) + 8:
        lo, hi = 0, len(text)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if _json_bytes(text[:mid]) <= max(2, max_json_bytes):
                lo = mid
            else:
                hi = mid - 1
        return text[:lo]
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if _json_bytes(text[:mid] + suffix) <= max_json_bytes:
            lo = mid
        else:
            hi = mid - 1
    return text[:lo].rstrip() + suffix


def _extract_date(raw: str) -> str:
    m = _DATE_RE.search(raw)
    return m.group(1) if m else ""


def parse_patterns(content: str) -> list[PatternEntry]:
    """容错解析 watch/patterns.md 中的 `## Pxxx 标题` 规律条目（用于面板展示与优先级裁剪）。"""
    entries: list[PatternEntry] = []
    cur_id = ""
    cur_title = ""
    fields: dict[str, list[str]] = {}
    cur_field = ""

    def flush() -> None:
        if not cur_id:
            return
        get = lambda k: " ".join(fields.get(k, ())).strip()
        raw_status = get("状态")
        status = _STATUS_NORMALIZE.get(raw_status, raw_status or "候选")
        impact = get("可改变的判断") or get("判断影响")
        entries.append(
            PatternEntry(
                id=cur_id,
                title=cur_title,
                status=status,
                kind=get("类型") or "行为关联",
                updated=_extract_date(get("更新")),
                recheck=_extract_date(get("复验")),
                scope=get("适用"),
                evidence=get("证据"),
                limits=get("限制"),
                counterexample=get("反例"),
                alternatives=get("竞争解释"),
                impact=impact,
                next_check=get("下次验证"),
                evidence_ref=get("证据索引"),
            )
        )

    for raw in content.splitlines():
        line = raw.strip()
        if not line or line == "---":
            continue
        if m_head := _PATTERN_HEAD_RE.match(line):
            flush()
            cur_id = m_head.group(1).strip()
            cur_title = m_head.group(2).strip()
            fields = {}
            cur_field = ""
            continue
        if not cur_id:
            continue
        if m_field := _FIELD_RE.match(line):
            cur_field = m_field.group(1)
            val = m_field.group(2).strip()
            fields[cur_field] = [val] if val else []
        elif cur_field:
            fields.setdefault(cur_field, []).append(line)
    flush()
    return entries


def parse_patterns_for_panel(content: str, today: date) -> dict[str, object]:
    entries = parse_patterns(content)
    items = [entry.to_panel_dict(today) for entry in entries]
    due_recheck = sum(
        1 for item in items
        if isinstance(item.get("days_left"), int) and cast(int, item["days_left"]) <= 0
    )
    by_status: dict[str, int] = {}
    for entry in entries:
        by_status[entry.status] = by_status.get(entry.status, 0) + 1
    return {
        "total": len(items),
        "due_recheck": due_recheck,
        "by_status": by_status,
        "items": items,
    }


def parse_patterns_summary_for_panel(
    content: str,
    today: date,
    *,
    offset: int = 0,
    limit: int = 50,
    max_bytes: int = 32 * 1024,
) -> dict[str, object]:
    """返回账本规律列表的轻量摘要分页（不含大段 evidence/scope 等，按需展开再查单条）。"""
    entries = parse_patterns(content)
    total = len(entries)
    due_recheck = 0
    by_status: dict[str, int] = {}
    for entry in entries:
        days_left = entry._days_left(today)
        if days_left is not None and days_left <= 0:
            due_recheck += 1
        by_status[entry.status] = by_status.get(entry.status, 0) + 1

    off = max(0, min(offset, total))
    lim = max(1, min(limit, 100))
    items: list[dict[str, object]] = []
    resp: dict[str, object] = {
        "total": total,
        "due_recheck": due_recheck,
        "by_status": by_status,
        "items": items,
        "offset": off,
        "next_offset": None,
    }
    for entry in entries[off : off + lim]:
        summary = entry.to_summary_dict(today)
        items.append(summary)
        resp["next_offset"] = off + len(items) if off + len(items) < total else None
        if _json_bytes(resp) > max_bytes:
            if len(items) > 1:
                items.pop()
                resp["next_offset"] = off + len(items) if off + len(items) < total else None
                break
            # 单条摘要已超限：裁剪标题确保游标能推进且不超过 max_bytes
            summary["title"] = _clip_text(str(summary["title"]), 60)
            resp["next_offset"] = off + len(items) if off + len(items) < total else None
            break
    return resp


def read_pattern_detail(
    content: str,
    pattern_id: str,
    today: date,
    *,
    max_bytes: int = 128 * 1024,
) -> dict[str, object] | None:
    """按 ID 返回单条规律完整结构化详情，并对超长字段做 JSON 字节预算兜底。"""
    target_id = pattern_id.strip()
    if not target_id:
        return None
    matched = next((entry for entry in parse_patterns(content) if entry.id == target_id), None)
    if matched is None:
        return None
    detail: dict[str, object] = {**matched.to_panel_dict(today), "truncated": False}
    if _json_bytes(detail) <= max_bytes:
        return detail

    # 超出预算时优先从最长正文段裁剪，保留其余字段完整与结构合法
    detail["truncated"] = True
    text_fields = ("evidence", "alternatives", "counterexample", "limits", "scope", "impact", "next_check", "evidence_ref")
    while _json_bytes(detail) > max_bytes:
        excess = _json_bytes(detail) - max_bytes
        longest_key = max(text_fields, key=lambda k: _json_bytes(detail.get(k, "")))
        cur_val = str(detail.get(longest_key) or "")
        cur_bytes = _json_bytes(cur_val)
        if cur_bytes <= 16:
            break
        target_field_bytes = max(16, cur_bytes - excess - 64)
        trimmed = _trim_str_to_json_budget(cur_val, target_field_bytes)
        if trimmed == cur_val:
            detail[longest_key] = _trim_str_to_json_budget(cur_val, max(2, cur_bytes // 2), suffix="…")
        else:
            detail[longest_key] = trimmed
    return detail


def clip_patterns_for_context(content: str, limit: int, today: date | None = None) -> str:
    """按复验紧迫度与受质疑状态优先摘要 patterns.md，防止靠后的待复验规律被截断不可见。"""
    stripped = content.strip()
    if len(stripped) <= limit:
        return stripped
    entries = parse_patterns(stripped)
    if not entries:
        return stripped[: max(0, limit - 1)] + "…" if limit > 1 else stripped[:limit]

    ref_day = today or date.today()

    def _priority(entry: PatternEntry) -> tuple[int, int, str]:
        days_left = 9999
        if entry.recheck:
            try:
                days_left = (date.fromisoformat(entry.recheck) - ref_day).days
            except ValueError:
                days_left = 9999
        if entry.status == "受质疑":
            tier = 0
        elif days_left <= 0:
            tier = 1
        elif days_left <= 7:
            tier = 2
        elif entry.status == "多次复现":
            tier = 3
        elif entry.status == "初步支持":
            tier = 4
        else:
            tier = 5
        return (tier, days_left, entry.id)

    ordered = sorted(entries, key=_priority)
    notice = "\n……（已按受质疑/待复验优先摘要，完整全文见 watch/patterns.md）"
    usable = max(120, limit - len(notice))
    blocks: list[str] = []
    used = 0
    for entry in ordered:
        compact = (
            f"## {entry.id} {entry.title}\n"
            f"状态：{entry.status}｜复验：{entry.recheck}｜适用：{entry.scope}\n"
            f"证据：{entry.evidence}\n"
            f"反例：{entry.counterexample}\n"
            f"可改变的判断：{entry.impact}"
        )
        sep = 2 if blocks else 0
        if used + sep + len(compact) <= usable:
            blocks.append(compact)
            used += sep + len(compact)
            continue
        short_line = f"- {entry.id} [{entry.status}｜复验 {entry.recheck}] {entry.title}：{entry.impact[:60]}"
        if used + sep + len(short_line) <= usable:
            blocks.append(short_line)
            used += sep + len(short_line)
    if not blocks:
        return stripped[:usable] + notice
    return "\n\n".join(blocks) + notice

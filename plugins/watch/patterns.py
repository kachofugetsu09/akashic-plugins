"""行为规律本（watch/patterns.md）的轻量解析、面板摘要与按优先级上下文裁剪。"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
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

    def to_panel_dict(self, today: date) -> dict[str, object]:
        days_left: int | None = None
        if self.recheck:
            try:
                days_left = (date.fromisoformat(self.recheck) - today).days
            except ValueError:
                days_left = None
        return {
            "id": self.id,
            "title": self.title,
            "status": self.status,
            "kind": self.kind,
            "updated": self.updated,
            "recheck": self.recheck,
            "days_left": days_left,
            "scope": self.scope,
            "evidence": self.evidence,
            "limits": self.limits,
            "counterexample": self.counterexample,
            "alternatives": self.alternatives,
            "impact": self.impact,
            "next_check": self.next_check,
            "evidence_ref": self.evidence_ref,
        }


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

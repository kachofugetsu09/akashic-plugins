"""声明式后台 Loop 加载、自动快照、调度与客观运行账本。"""
from __future__ import annotations

import hashlib
import logging
import re
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Literal

from .events import read_day, read_routes

logger = logging.getLogger(__name__)

BUILTIN_DIR = Path(__file__).resolve().parent / "loops"
BUILTIN_ORDER = ("curate", "explore", "study", "memory", "meta", "ideate")
RESERVED_NAMES = frozenset({"wake", "review", "dream", "inbox", "question", "loops"})
VALID_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")
CLOCK_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")
REVIEW_OFFSET_RE = re.compile(r"^review_at(?:([+-])(\d{1,3})m)?$")
EVERY_RE = re.compile(r"^every\s+(\d{1,3})\s*([hm])$")
AFTER_RE = re.compile(r"^after:([a-z0-9][a-z0-9_-]{0,39})$")
ONCE_RE = re.compile(r"^once(?:\s+(\d{4}-\d{2}-\d{2})[ t](\d{1,2}):(\d{2}))?$")
HISTORY_KEEP = 20
RUN_HISTORY_KEEP = 14

VALID_CONTEXTS = frozenset({
    "talk",
    "state",
    "stats",
    "trail",
    "inbox",
    "notes",
    "orders",
    "questions",
    "patterns",
    "sparks",
    "ledger",
    "stream_stats",
    "expiring",
    "side",
    "journal",
})
VALID_FRONTMATTER_KEYS = frozenset({
    "name",
    "label",
    "schedule",
    "enabled",
    "context",
    "expires",
    "reasoning_effort",
})
VALID_REASONING_EFFORTS = frozenset({"low", "medium", "high", "xhigh", "inherit"})


@dataclass(frozen=True, slots=True)
class LoopSpec:
    name: str
    label: str
    schedule: str
    enabled: bool
    context: tuple[str, ...]
    body: str
    source: Literal["builtin", "override", "custom"]
    path: Path
    expires: str | None = None
    reasoning_effort: str | None = None


def _strip_quotes(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        return value[1:-1].strip()
    return value


def _parse_bool(raw: str) -> bool | None:
    low = _strip_quotes(raw).lower()
    if low in ("true", "yes", "on", "1"):
        return True
    if low in ("false", "no", "off", "0"):
        return False
    return None


def _parse_list(raw: str) -> tuple[str, ...]:
    text = raw.strip()
    if text.startswith("[") and text.endswith("]"):
        text = text[1:-1]
    items = [_strip_quotes(part) for part in text.split(",")]
    return tuple(item for item in items if item)


def parse_once_schedule(schedule: str, ref: datetime | None = None) -> tuple[bool, datetime | None]:
    """解析 once / once YYYY-MM-DD HH:MM（兼容 T 分隔）；非法日期返回 (False, None)。"""
    s = schedule.strip().lower()
    m = ONCE_RE.fullmatch(s)
    if not m:
        return False, None
    if not m.group(1):
        return True, None
    hour, minute = int(m.group(2)), int(m.group(3))
    if hour > 23 or minute > 59:
        return False, None
    try:
        dt = datetime.fromisoformat(f"{m.group(1)}T{hour:02d}:{minute:02d}")
    except ValueError:
        return False, None
    if ref is not None and ref.tzinfo is not None:
        dt = dt.replace(tzinfo=ref.tzinfo)
    return True, dt


def is_once_schedule(schedule: str) -> bool:
    ok, _ = parse_once_schedule(schedule)
    return ok


def validate_schedule(schedule: str) -> bool:
    s = schedule.strip().lower()
    if s == "manual":
        return True
    if is_once_schedule(s):
        return True
    if s.startswith("daily "):
        arg = s[6:].strip()
        if CLOCK_RE.fullmatch(arg):
            return True
        return REVIEW_OFFSET_RE.fullmatch(arg) is not None
    m = EVERY_RE.fullmatch(s)
    if m:
        val, unit = int(m.group(1)), m.group(2)
        minutes = val * 60 if unit == "h" else val
        return 15 <= minutes <= 7 * 24 * 60
    return AFTER_RE.fullmatch(s) is not None


def parse_loop_file(
    path: Path,
    source: Literal["builtin", "override", "custom"],
    *,
    builtin_fallback: LoopSpec | None = None,
) -> tuple[LoopSpec | None, str | None]:
    """解析单个 Markdown Loop 定义文件；格式错误时返回 (None, reason)。"""
    stem = path.stem.strip().lower()
    if not VALID_NAME_RE.fullmatch(stem) or stem in RESERVED_NAMES:
        return None, f"非法或保留的 loop 文件名：{path.name}"
    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as error:
        return None, f"读取或解码失败：{error}"

    lines = raw.splitlines()
    if not lines or lines[0].strip() != "---":
        return None, "缺少 YAML frontmatter 起始分隔符 ---"
    end_idx = -1
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            end_idx = idx
            break
    if end_idx == -1:
        return None, "缺少 YAML frontmatter 结束分隔符 ---"

    meta: dict[str, str] = {}
    for line in lines[1:end_idx]:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if ":" not in stripped:
            return None, f"frontmatter 行格式无效：{stripped[:60]}"
        key, value = stripped.split(":", 1)
        norm_key = key.strip().lower()
        if norm_key not in VALID_FRONTMATTER_KEYS:
            return None, f"未知 frontmatter 字段：{norm_key}"
        meta[norm_key] = value.strip()

    declared_name = _strip_quotes(meta.get("name", stem)).lower()
    if declared_name != stem:
        return None, f"frontmatter name ({declared_name}) 与文件名 ({stem}) 不一致"

    enabled = True
    if "enabled" in meta:
        parsed_enabled = _parse_bool(meta["enabled"])
        if parsed_enabled is None:
            return None, f"enabled 不是布尔值：{meta['enabled']}"
        enabled = parsed_enabled

    body = "\n".join(lines[end_idx + 1 :]).strip()
    if not body:
        if builtin_fallback is not None:
            body = builtin_fallback.body
        elif enabled:
            return None, "正文为空"

    label = _strip_quotes(meta.get("label", "")) or (builtin_fallback.label if builtin_fallback else stem)

    if "schedule" in meta and _strip_quotes(meta["schedule"]):
        schedule = _strip_quotes(meta["schedule"]).strip().lower()
    elif builtin_fallback is not None:
        schedule = builtin_fallback.schedule
    elif not enabled:
        schedule = "manual"
    else:
        return None, "缺少必填字段 schedule"

    if not validate_schedule(schedule):
        return None, f"schedule 无效：{schedule}"

    if "context" in meta:
        parsed_ctx = tuple(item.lower() for item in _parse_list(meta["context"]) if item.lower() in VALID_CONTEXTS)
        context = parsed_ctx
    elif builtin_fallback is not None:
        context = builtin_fallback.context
    else:
        context = ("talk", "trail")

    expires: str | None = None
    if meta.get("expires"):
        exp_text = _strip_quotes(meta["expires"])
        try:
            _ = date.fromisoformat(exp_text)
        except ValueError:
            return None, f"expires 不是 YYYY-MM-DD：{exp_text}"
        expires = exp_text

    reasoning_effort: str | None = builtin_fallback.reasoning_effort if builtin_fallback is not None else None
    if "reasoning_effort" in meta:
        raw_effort = _strip_quotes(meta["reasoning_effort"]).strip().lower()
        if not raw_effort or raw_effort == "inherit":
            reasoning_effort = None
        elif raw_effort in VALID_REASONING_EFFORTS:
            reasoning_effort = raw_effort
        else:
            return None, f"reasoning_effort 无效：{raw_effort}"

    return LoopSpec(
        name=stem,
        label=label,
        schedule=schedule,
        enabled=enabled,
        context=context,
        body=body,
        source=source,
        path=path,
        expires=expires,
        reasoning_effort=reasoning_effort,
    ), None


def _sort_key(spec: LoopSpec) -> tuple[int, str]:
    try:
        return (BUILTIN_ORDER.index(spec.name), spec.name)
    except ValueError:
        return (len(BUILTIN_ORDER), spec.name)


def _cycle_members(specs: Mapping[str, LoopSpec]) -> set[str]:
    """返回 after: 依赖图中位于环上的所有 loop 名称。"""
    in_cycle: set[str] = set()
    for start in specs:
        seen_order: list[str] = []
        seen_idx: dict[str, int] = {}
        cur: str | None = start
        while cur and cur in specs:
            if cur in seen_idx:
                in_cycle.update(seen_order[seen_idx[cur]:])
                break
            seen_idx[cur] = len(seen_order)
            seen_order.append(cur)
            m_after = AFTER_RE.fullmatch(specs[cur].schedule.strip().lower())
            cur = m_after.group(1) if m_after else None
    return in_cycle


def _topo_sort(specs: Mapping[str, LoopSpec]) -> list[LoopSpec]:
    """按 after: 依赖拓扑排序，同层保持 _sort_key 稳定顺序。"""
    remaining = dict(specs)
    ordered: list[LoopSpec] = []
    while remaining:
        ready = []
        for spec in remaining.values():
            m_after = AFTER_RE.fullmatch(spec.schedule.strip().lower())
            dep = m_after.group(1) if m_after else None
            if not dep or dep not in remaining:
                ready.append(spec)
        if not ready:
            ordered.extend(sorted(remaining.values(), key=_sort_key))
            break
        ready.sort(key=_sort_key)
        pick = ready[0]
        ordered.append(pick)
        del remaining[pick.name]
    return ordered


def load_loops(
    workspace_watch_root: Path,
    today: date,
    builtin_dir: Path = BUILTIN_DIR,
) -> tuple[list[LoopSpec], list[str]]:
    """双层加载：内置默认 + workspace/watch/loops/*.md 同名覆盖/新增，坏文件与成环覆写安全回退。"""
    specs: dict[str, LoopSpec] = {}
    warnings: list[str] = []

    if builtin_dir.is_dir():
        for path in sorted(builtin_dir.glob("*.md")):
            spec, err = parse_loop_file(path, "builtin")
            if spec is not None:
                specs[spec.name] = spec
            elif err:
                warnings.append(f"内置 loop {path.name} 解析失败：{err}")

    builtins = dict(specs)

    override_dir = workspace_watch_root / "loops"
    if override_dir.is_dir():
        for path in sorted(override_dir.glob("*.md")):
            if path.name.startswith("."):
                continue
            stem_key = path.stem.strip().lower()
            builtin_spec = builtins.get(stem_key)
            is_builtin = builtin_spec is not None
            spec, err = parse_loop_file(
                path,
                "override" if is_builtin else "custom",
                builtin_fallback=builtin_spec,
            )
            if spec is None:
                msg = f"工作区 loop {path.name} 无效（{err}），{'已回退到内置默认' if is_builtin else '已跳过'}"
                warnings.append(msg)
                logger.warning("[watch/loops] %s", msg)
                continue
            if spec.expires and spec.expires < today.isoformat():
                if is_builtin:
                    warnings.append(f"工作区覆写 {spec.name} 已于 {spec.expires} 过期，已恢复内置默认")
                    continue
                warnings.append(f"工作区 loop {spec.name} 已于 {spec.expires} 过期，已自动停用")
                specs[spec.name] = replace(spec, enabled=False)
                continue
            specs[spec.name] = spec

    # 升级兼容与死环保护：检测 after: 成环，先将涉环工作区覆写回退到内置默认，再停用剩余成环自定义项
    for _ in range(len(specs) + 1):
        cycle = _cycle_members(specs)
        if not cycle:
            break
        fixed = False
        for name in sorted(cycle):
            cur_spec = specs[name]
            if cur_spec.source == "override" and name in builtins:
                msg = f"工作区覆写 {name}（schedule: {cur_spec.schedule}）与现有调度形成 after 依赖环，已回退到内置默认"
                warnings.append(msg)
                logger.warning("[watch/loops] %s", msg)
                specs[name] = builtins[name]
                fixed = True
        if fixed:
            continue
        disabled_any = False
        for name in sorted(cycle):
            cur_spec = specs[name]
            if cur_spec.source == "custom" and (cur_spec.enabled or AFTER_RE.fullmatch(cur_spec.schedule.strip().lower())):
                msg = f"工作区 loop {name}（schedule: {cur_spec.schedule}）形成 after 依赖环，已自动停用"
                warnings.append(msg)
                logger.warning("[watch/loops] %s", msg)
                specs[name] = replace(cur_spec, schedule="manual", enabled=False)
                disabled_any = True
        if not disabled_any:
            break

    for spec in specs.values():
        if not spec.enabled:
            continue
        m_after = AFTER_RE.fullmatch(spec.schedule.strip().lower())
        if m_after and m_after.group(1) not in specs:
            warnings.append(f"Loop {spec.name} 依赖不存在的上游 {m_after.group(1)}，不会自动触发")

    ordered = _topo_sort(specs)
    return ordered, warnings


def snapshot_workspace_loops(
    workspace_watch_root: Path,
    known_hashes: dict[str, str],
    now: datetime,
) -> dict[str, str]:
    """检测 workspace/watch/loops/*.md 内容变化并自动存档至 .history/。"""
    override_dir = workspace_watch_root / "loops"
    if not override_dir.is_dir():
        return dict(known_hashes)

    updated = dict(known_hashes)
    history_dir = override_dir / ".history"
    stamp = f"{now:%Y%m%d-%H%M%S}"

    for path in sorted(override_dir.glob("*.md")):
        if path.name.startswith("."):
            continue
        try:
            content = path.read_bytes()
        except OSError:
            continue
        digest = hashlib.sha256(content).hexdigest()
        if updated.get(path.stem) == digest:
            continue
        history_dir.mkdir(parents=True, exist_ok=True)
        snap = history_dir / f"{path.stem}-{stamp}-{digest[:8]}.md"
        snap.write_bytes(content)
        updated[path.stem] = digest
        # 每个 loop 只保留最近 HISTORY_KEEP 份历史快照（精确匹配 stem-时间戳-哈希，避免前缀串删）
        snap_re = re.compile(rf"^{re.escape(path.stem)}-\d{{8}}-\d{{6}}-[0-9a-f]{{8}}\.md$")
        existing = sorted(p for p in history_dir.iterdir() if p.is_file() and snap_re.fullmatch(p.name))
        for stale in existing[:-HISTORY_KEEP]:
            try:
                stale.unlink()
            except OSError:
                pass

    return updated


def snapshot_watch_md(
    workspace_watch_root: Path,
    known_hash: str,
    now: datetime,
) -> str:
    """检测 workspace/watch/WATCH.md 变化并自动存档至 watch/.history/，防止跨环改写失误无法回退。"""
    watch_md = workspace_watch_root / "WATCH.md"
    if not watch_md.is_file():
        return known_hash
    try:
        content = watch_md.read_bytes()
    except OSError:
        return known_hash
    digest = hashlib.sha256(content).hexdigest()
    if digest == known_hash:
        return known_hash
    history_dir = workspace_watch_root / ".history"
    history_dir.mkdir(parents=True, exist_ok=True)
    stamp = f"{now:%Y%m%d-%H%M%S}"
    snap = history_dir / f"WATCH-{stamp}-{digest[:8]}.md"
    snap.write_bytes(content)
    snap_re = re.compile(r"^WATCH-\d{8}-\d{6}-[0-9a-f]{8}\.md$")
    existing = sorted(p for p in history_dir.iterdir() if p.is_file() and snap_re.fullmatch(p.name))
    for stale in existing[:-HISTORY_KEEP]:
        try:
            stale.unlink()
        except OSError:
            pass
    return digest


def retire_once_loop(path: Path, *, expected_sha256: str | None = None) -> bool:
    """将工作区一次性 Loop 文件的 frontmatter 原子置为 enabled: false 以自动退役；若提供 expected_sha256 且文件已变则不误停新版。"""
    if not path.is_file():
        return False
    try:
        raw_bytes = path.read_bytes()
    except OSError:
        return False
    if expected_sha256 is not None and hashlib.sha256(raw_bytes).hexdigest() != expected_sha256:
        return False
    try:
        raw = raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return False
    lines = raw.splitlines()
    if not lines or lines[0].strip() != "---":
        return False
    end_idx = -1
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            end_idx = idx
            break
    if end_idx == -1:
        return False

    replaced = False
    new_lines: list[str] = [lines[0]]
    for line in lines[1:end_idx]:
        stripped = line.strip()
        if ":" in stripped and not stripped.startswith("#"):
            key, _ = stripped.split(":", 1)
            if key.strip().lower() == "enabled":
                new_lines.append("enabled: false")
                replaced = True
                continue
        new_lines.append(line)
    if not replaced:
        new_lines.append("enabled: false")
    new_lines.extend(lines[end_idx:])
    updated = "\n".join(new_lines) + ("\n" if raw.endswith("\n") else "")
    if updated == raw:
        return True
    tmp = path.with_name(f".{path.name}.retire.tmp")
    try:
        tmp.write_text(updated, encoding="utf-8")
        tmp.replace(path)
        return True
    except OSError:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        return False


def _resolve_daily_minutes(arg: str, review_at: str) -> int | None:
    m_clock = CLOCK_RE.fullmatch(arg)
    if m_clock:
        return int(m_clock.group(1)) * 60 + int(m_clock.group(2))
    m_off = REVIEW_OFFSET_RE.fullmatch(arg)
    if m_off:
        if review_at == "off":
            return None
        base_m = CLOCK_RE.fullmatch(review_at.strip())
        if not base_m:
            return None
        base = int(base_m.group(1)) * 60 + int(base_m.group(2))
        if m_off.group(1) and m_off.group(2):
            delta = int(m_off.group(2))
            if m_off.group(1) == "-":
                delta = -delta
            # 钳位在当日 00:00..23:59，避免减法跨日回绕导致当天不跑
            return max(0, min(23 * 60 + 59, base + delta))
        return base
    return None


def _parse_iso_dt(raw: str | None, ref: datetime) -> datetime | None:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None and ref.tzinfo is not None:
        return dt.replace(tzinfo=ref.tzinfo)
    if dt.tzinfo is not None and ref.tzinfo is None:
        return dt.replace(tzinfo=None)
    return dt


def _root_schedule(spec: LoopSpec, by_name: Mapping[str, LoopSpec]) -> str:
    """沿 after: 链路向上找到根调度表达式（防自环）。"""
    visited = {spec.name}
    cur = spec
    while True:
        s = cur.schedule.strip().lower()
        m_after = AFTER_RE.fullmatch(s)
        if not m_after:
            return s
        dep = m_after.group(1)
        if dep in visited or dep not in by_name:
            return s
        visited.add(dep)
        cur = by_name[dep]


def due_loops(
    specs: Sequence[LoopSpec],
    *,
    loop_days: Mapping[str, str],
    loop_last: Mapping[str, str],
    now: datetime,
    review_at: str,
    chain_day: str | None = None,
) -> list[LoopSpec]:
    """返回此刻已到点且尚未完成的 Loop（按拓扑顺序排列）。"""
    today = chain_day or f"{now:%Y-%m-%d}"
    now_minutes = now.hour * 60 + now.minute
    by_name = {spec.name: spec for spec in specs}
    due: list[LoopSpec] = []

    for spec in specs:
        if not spec.enabled:
            continue
        s = spec.schedule.strip().lower()
        if s == "manual":
            continue
        is_once, once_dt = parse_once_schedule(s, now)
        if is_once:
            if once_dt is None or now >= once_dt:
                due.append(spec)
            continue
        if s.startswith("daily "):
            if loop_days.get(spec.name) == today:
                continue
            target = _resolve_daily_minutes(s[6:].strip(), review_at)
            if target is not None and now_minutes >= target:
                due.append(spec)
            continue
        m_after = AFTER_RE.fullmatch(s)
        if m_after:
            root_sched = _root_schedule(spec, by_name)
            # 若整条依赖链挂在 daily review_at 上，且当前关闭了复盘，则整条链都不再触发
            if root_sched.startswith("daily ") and REVIEW_OFFSET_RE.fullmatch(root_sched[6:].strip()) and review_at == "off":
                continue

            dep = m_after.group(1)
            if EVERY_RE.fullmatch(root_sched) or is_once_schedule(root_sched):
                # 挂在 every 周期上的下游链：比较上游最近完成时间与自身最近完成时间
                visited = {spec.name}
                cur = dep
                self_last = _parse_iso_dt(loop_last.get(spec.name), now)
                ready = False
                while cur and cur not in visited:
                    visited.add(cur)
                    dep_last = _parse_iso_dt(loop_last.get(cur), now)
                    if dep_last is not None:
                        if self_last is None or dep_last > self_last:
                            ready = True
                        break
                    dep_spec = by_name.get(cur)
                    if dep_spec is None or dep_spec.enabled:
                        break
                    dep_after = AFTER_RE.fullmatch(dep_spec.schedule.strip().lower())
                    cur = dep_after.group(1) if dep_after else ""
                if ready:
                    due.append(spec)
                continue

            if loop_days.get(spec.name) == today:
                continue
            # 日链依赖：仅当前置在归属日已完结（或前置被禁用且其上游已完成/已到点），才触发本 loop；同时防自环
            visited = {spec.name}
            ready = False
            cur = dep
            while cur and cur not in visited:
                visited.add(cur)
                if loop_days.get(cur) == today:
                    ready = True
                    break
                dep_spec = by_name.get(cur)
                if dep_spec is None or dep_spec.enabled:
                    break
                dep_sched = dep_spec.schedule.strip().lower()
                if dep_sched.startswith("daily "):
                    dep_target = _resolve_daily_minutes(dep_sched[6:].strip(), review_at)
                    if dep_target is not None and now_minutes >= dep_target:
                        ready = True
                    break
                dep_after = AFTER_RE.fullmatch(dep_sched)
                cur = dep_after.group(1) if dep_after else ""
            if ready:
                due.append(spec)
            continue
        m_every = EVERY_RE.fullmatch(s)
        if m_every:
            if spec.source == "builtin" and review_at == "off":
                continue
            val, unit = int(m_every.group(1)), m_every.group(2)
            interval = timedelta(hours=val) if unit == "h" else timedelta(minutes=val)
            last_dt = _parse_iso_dt(loop_last.get(spec.name), now)
            if last_dt is None or now - last_dt >= interval:
                due.append(spec)

    return due


def next_due_at(
    specs: Sequence[LoopSpec],
    *,
    loop_days: Mapping[str, str],
    loop_last: Mapping[str, str],
    now: datetime,
    review_at: str,
    strictly_after_now: bool = False,
) -> datetime | None:
    """计算启用中的后台 Loop 下一次最近到期时刻（用于动态缩短轮询等待，及时响应 once/短时预约）。"""
    today = f"{now:%Y-%m-%d}"
    earliest: datetime | None = None

    for spec in specs:
        if not spec.enabled:
            continue
        s = spec.schedule.strip().lower()
        candidate: datetime | None = None
        is_once, once_dt = parse_once_schedule(s, now)
        if is_once:
            candidate = now if (once_dt is None or once_dt <= now) else once_dt
        elif s.startswith("daily "):
            target = _resolve_daily_minutes(s[6:].strip(), review_at)
            if target is not None:
                h, m = divmod(target, 60)
                if loop_days.get(spec.name) == today:
                    next_day = now.date() + timedelta(days=1)
                    candidate = datetime(next_day.year, next_day.month, next_day.day, h, m, tzinfo=now.tzinfo)
                else:
                    moment = datetime(now.year, now.month, now.day, h, m, tzinfo=now.tzinfo)
                    candidate = now if moment <= now else moment
        else:
            m_every = EVERY_RE.fullmatch(s)
            if m_every:
                if spec.source == "builtin" and review_at == "off":
                    continue
                val, unit = int(m_every.group(1)), m_every.group(2)
                interval = timedelta(hours=val) if unit == "h" else timedelta(minutes=val)
                last_dt = _parse_iso_dt(loop_last.get(spec.name), now)
                if last_dt is None:
                    candidate = now
                else:
                    moment = last_dt + interval
                    candidate = now if moment <= now else moment
        if candidate is not None and strictly_after_now and candidate <= now:
            continue
        if candidate is not None and (earliest is None or candidate < earliest):
            earliest = candidate
    return earliest


def record_loop_run(
    runs: dict[str, list[dict[str, object]]],
    name: str,
    *,
    now: datetime,
    status: str,
    duration_s: float,
    changed_files: Sequence[str],
    pushed: bool,
    session_id: str,
    run_id: str = "",
    tool_actions: Sequence[str] = (),
) -> None:
    """记录单次 Loop 运行的纯客观指标，每个 Loop 仅保留最近 14 条。"""
    actions = list(tool_actions)
    entry: dict[str, object] = {
        "at": now.isoformat(timespec="seconds"),
        "day": f"{now:%Y-%m-%d}",
        "status": status,
        "duration_s": round(max(0.0, duration_s), 1),
        "changed": list(changed_files),
        "pushed": pushed,
        "effective": bool(changed_files or actions or pushed),
        "session": session_id,
    }
    if actions:
        entry["tool_actions"] = actions
    if run_id:
        entry["run_id"] = run_id
    bucket = list(runs.get(name) or [])
    bucket.append(entry)
    runs[name] = bucket[-RUN_HISTORY_KEEP:]


def build_stream_stats(root: Path, now: datetime) -> str:
    """长窗按到达日统计，避免来源自报的发布时间把新到事件移出窗口。"""
    cutoff = (now - timedelta(hours=24)).isoformat(timespec="seconds")
    now_iso = now.isoformat(timespec="seconds")
    recent: Counter[str] = Counter()
    counts: dict[str, Counter[str]] = {}
    dates = 14
    files = 0
    try:
        routes = read_routes(root, now, dates)
        for offset in range(dates):
            day = now.date() - timedelta(days=offset)
            files += int((root / "events" / f"{day}.jsonl").is_file())
            for event in read_day(root, day, strict=True):
                if not all(isinstance(v, str) for v in (event.id, event.source, event.at)):
                    raise ValueError("事件字段损坏")
                if offset <= 1 and cutoff <= event.at <= now_iso:
                    recent[event.source] += 1
                route = routes[event.id][1] if event.id in routes else "?"
                counts.setdefault(event.source, Counter())[route] += 1
    except (OSError, ValueError) as exc:
        logger.warning("读取事件分布失败：%s", exc)
        return "事件统计不可用，不能据此认定来源无事件。"

    # 不解析嘱托。末尾标记让看不到完整清单的读者知道需要回查原始记录。
    lines = [f"近 14 天到达记录（有文件 {files}/14 天，{len(counts)} 源），总数/log/inbox/wake，差额为去向未知。"
             "仅见「来源列完」且记录齐全时，未列来源才可按窗内无记录核查。"]
    size = 0
    for source, c in sorted(counts.items()):
        row = f"{' '.join(source.split())} {sum(c.values())}/{c['log']}/{c['inbox']}/{c['wake']}"
        size += len(row) + 1
        if size > 2000:
            lines.append("来源未列完，请查 watch/events/、watch/log/。")
            break
        lines.append(row)
    else:
        lines.append("来源列完")
    total = sum(recent.values())
    lines.append(f"近 24 小时事件流共 {total} 条（按来源降序）：" if total else "近 24 小时事件流：0 条。")
    for source, count in recent.most_common(15):
        lines.append(f"- `{source}`：{count} 条（{count * 100.0 / total:.1f}%）")
    return "\n".join(lines)


def render_ledger(
    specs: Sequence[LoopSpec],
    runs: Mapping[str, Sequence[Mapping[str, object]]],
    *,
    now: datetime,
    warnings: Sequence[str] = (),
    question_stats: str = "",
    guess_stats: str = "",
    stream_stats: str = "",
) -> str:
    """将客观运行统计渲染为 watch/loop_ledger.md，供 meta / curate 与人阅读。"""
    lines = [
        f"# Watch Loop 运行账本（更新于 {now:%Y-%m-%d %H:%M}）",
        "",
        "| Loop | 名称 | 来源 | 调度 | 状态 | 近14次(成功/总) | 改动/动作 | 连续空转 | 推送 | 平均耗时 | 最近运行 |",
        "|---|---|---|---|---|---:|---:|---:|---:|---:|---|",
    ]
    for spec in specs:
        history = list(runs.get(spec.name) or [])
        total = len(history)
        ok = sum(1 for item in history if item.get("status") == "complete")
        effective = sum(1 for item in history if item.get("effective"))
        pushed_cnt = sum(1 for item in history if item.get("pushed"))
        idle_streak = 0
        for item in reversed(history):
            if item.get("effective"):
                break
            idle_streak += 1
        durations: list[float] = []
        for item in history:
            dur = item.get("duration_s")
            if isinstance(dur, (int, float)):
                durations.append(float(dur))
        avg_s = f"{sum(durations) / len(durations):.1f}s" if durations else "-"
        if history:
            last = history[-1]
            last_str = f"{str(last.get('at', ''))[5:16]} ({last.get('status', '?')})"
        else:
            last_str = "从未"
        state_str = "启用" if spec.enabled else "停用"
        lines.append(
            f"| `{spec.name}` | {spec.label} | {spec.source} | `{spec.schedule}` | {state_str} | "
            f"{ok}/{total} | {effective} | {idle_streak} | {pushed_cnt} | {avg_s} | {last_str} |"
        )

    if warnings:
        lines.extend(["", "## 加载提醒", *(f"- {item}" for item in warnings)])
    if stream_stats:
        lines.extend(["", "## 事件流分布", stream_stats])
    if question_stats or guess_stats:
        ledger_stats = "\n\n".join(part for part in (question_stats, guess_stats) if part)
        lines.extend(["", "## 账本统计", ledger_stats])
    return "\n".join(lines) + "\n"


def write_ledger(root: Path, content: str) -> None:
    root.mkdir(parents=True, exist_ok=True)
    tmp = root / "loop_ledger.md.tmp"
    tmp.write_text(content, encoding="utf-8")
    tmp.replace(root / "loop_ledger.md")

"""Agent 可编程的手机交互流降噪 Filter 与多形态 Adapter 投影管线。

设计原则：
1. 原始流只追加不改写（events.sqlite3）；所有降噪与投影都是原始流上的可重放只读视图。
2. 责任链分层：
   - Filter (Raw -> Raw')：去噪、合并、抠除 UI 壳子，按 order 串行执行。
   - Adapter (Raw' -> Typed Items)：按消费方需要投影为多种输出形态：
     * "session_digest"：面向 Agent 阅读的高密度应用会话摘要（附 source_event_ids 血缘指针）。
     * "watch_event"：可被 Watch 接受的宽类型事件（对齐 source/title/text/url/at/state/key + 宽 data 字段，默认不自动投递）。
     * 任意自定义 output_kind（如 "habit_trace" / "topic_view"）：Agent 自定义结构。
3. 自定义模块通过独立 Python 隔离进程（python -I）执行，超时保护，不污染主进程。
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from collections import Counter, defaultdict
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, cast

from pydantic import BaseModel, ConfigDict, Field, ValidationError

ModuleRole = Literal["filter", "adapter"]

BUILTIN_DENOISE_ID = "builtin.default_denoise"
BUILTIN_DIGEST_ID = "builtin.session_digest"
BUILTIN_WATCH_SESSIONS_ID = "builtin.watch_sessions"

_MODULE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,63}$")
_PROGRESS_RE = re.compile(
    r"^(?:\d{1,3}%|百分之\s*\d{1,3}[。.]?|进行中|加载中|跳过\s*\d+|\d{1,2}:\d{2}(?::\d{2})?|\d+(?:\.\d+)?[万千KkMm]?)$"
)
_PURE_TIME_RE = re.compile(
    r"^(?:(?:今天|昨天|前天|周[一二三四五六日天]|星期[一二三四五六日天])\s*)?\d{1,2}:\d{2}$|^\d{2}/\d{2}$"
)
_SINGLE_SYM_RE = re.compile(r"^[\W_]{1,3}$")
_A11Y_UI_RE = re.compile(r"(?:，按钮|,按钮|,标签|，标签|的资料卡|头像$|消息免打扰$)")

_SUBPROCESS_TIMEOUT_S = 15
_MAX_CODE_BYTES = 64 * 1024
_MAX_OUTPUT_BYTES = 4 * 1024 * 1024

_RUNNER_WRAPPER = r"""
import importlib.util
import json
import sys

role = sys.argv[1]
module_path = sys.argv[2]

raw_in = sys.stdin.read()
payload = json.loads(raw_in)
events = payload["events"]
context = payload["context"]

spec = importlib.util.spec_from_file_location("user_stream_module", module_path)
if spec is None or spec.loader is None:
    raise RuntimeError("无法加载模块代码")
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)

fn_name = "transform" if role == "filter" else "adapt"
fn = getattr(mod, fn_name, None)
if not callable(fn):
    raise RuntimeError(f"模块必须定义可调用函数 {fn_name}(events, context)")

result = fn(events, context)
if not isinstance(result, list):
    raise TypeError(f"{fn_name}() 必须返回 list[dict]，实际返回 {type(result).__name__}")
for idx, item in enumerate(result):
    if not isinstance(item, dict):
        raise TypeError(f"{fn_name}() 返回的第 {idx} 项不是 dict")

sys.stdout.write(json.dumps(result, ensure_ascii=False, separators=(",", ":")))
"""


class PipelineModuleMeta(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=2, max_length=64)
    role: ModuleRole
    enabled: bool = True
    order: int = Field(default=100, ge=0, le=10_000)
    output_kind: str = Field(
        default="raw_events",
        min_length=1,
        max_length=64,
        description="Filter 固定为 raw_events；Adapter 可为 session_digest / watch_event / 任意自定义类型。",
    )
    emit_to_watch: bool = Field(
        default=False,
        description="仅当 role=adapter 且 output_kind=watch_event 时生效；默认 False，绝不默认刷爆 Watch。",
    )
    watch_source: str | None = Field(
        default=None,
        max_length=100,
        description="可选：投递到 Watch 时的默认 source 前缀（如 phone.behavior）。",
    )
    description: str = Field(default="", max_length=400)
    builtin: bool = False
    version: int = Field(default=1, ge=1)
    updated_at: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())
    notes: list[dict[str, object]] = Field(default_factory=list)


def _has_control_chars(text: str) -> bool:
    return any(ord(ch) < 32 and ch not in ("\n", "\t") for ch in text)


def _detect_auto_chrome(events: Sequence[Mapping[str, Any]]) -> dict[str, set[str]]:
    """无监督按 App 统计 context 帧文档频率，自动识别按钮/导航栏等固定 UI 壳子。"""
    pkg_frames: Counter[str] = Counter()
    pkg_text_df: dict[str, Counter[str]] = defaultdict(Counter)
    for ev in events:
        if ev.get("event_type") != "context":
            continue
        pkg = str(ev.get("package_name") or "")
        if not pkg:
            continue
        pkg_frames[pkg] += 1
        payload = ev.get("payload")
        if not isinstance(payload, Mapping):
            continue
        seen: set[str] = set()
        for key in ("texts", "added_texts"):
            vals = payload.get(key)
            if isinstance(vals, list):
                for item in vals:
                    if isinstance(item, str):
                        s = item.strip()
                        if s:
                            seen.add(s)
        for s in seen:
            pkg_text_df[pkg][s] += 1

    chrome: dict[str, set[str]] = defaultdict(set)
    for pkg, counter in pkg_text_df.items():
        n_frames = pkg_frames[pkg]
        if n_frames < 5:
            continue
        for txt, df in counter.items():
            if len(txt) <= 24 and df >= 5 and (df / n_frames) >= 0.15:
                chrome[pkg].add(txt)
    return chrome


def _is_noise_text(pkg: str, text: str, chrome: Mapping[str, set[str]]) -> bool:
    t = text.strip()
    if not t or len(t) < 2:
        return True
    if t in chrome.get(pkg, ()):
        return True
    if _PROGRESS_RE.match(t) or _PURE_TIME_RE.match(t) or _SINGLE_SYM_RE.match(t):
        return True
    return _has_control_chars(t)


def builtin_default_denoise(
    events: Sequence[Mapping[str, Any]],
    context: dict[str, Any],
) -> list[dict[str, Any]]:
    """内置通用无监督降噪 Filter（零 App 硬编码）。"""
    chrome = _detect_auto_chrome(events)
    context["auto_chrome"] = {pkg: sorted(words) for pkg, words in chrome.items() if words}

    out: list[dict[str, Any]] = []
    pending_edit: dict[str, Any] | None = None
    last_click_key: tuple[str, str, str] | None = None
    last_click_ts: int = 0

    def flush_edit() -> None:
        nonlocal pending_edit
        if pending_edit is not None:
            out.append(pending_edit)
            pending_edit = None

    for raw in events:
        ev = dict(raw)
        et = str(ev.get("event_type") or "")
        pkg = str(ev.get("package_name") or "")
        ts_ms = int(ev.get("ts_ms") or 0)
        payload_raw = ev.get("payload")
        payload = dict(payload_raw) if isinstance(payload_raw, Mapping) else {}

        # 1. 过滤纯进度条 / 加载态 state 噪音，仅保留真正的勾选/选中状态翻转或非进度语义状态
        if et == "state":
            st_val = str(payload.get("state") or "").strip()
            has_flip = (
                payload.get("previous_observed_checked") is not None
                or payload.get("previous_observed_selected") is not None
            )
            if not has_flip and (not st_val or _PROGRESS_RE.match(st_val) or _is_noise_text(pkg, st_val, chrome)):
                continue
            out.append(ev)
            continue

        # 2. 合并同输入框 12s 内的打字前缀 / 退格中间态
        if et == "edit":
            txt = str(payload.get("text") or "").strip()
            if not txt or _has_control_chars(txt):
                continue
            cid = str(payload.get("control_id") or "")
            if pending_edit is not None:
                p_pkg = str(pending_edit.get("package_name") or "")
                p_payload = cast(dict[str, Any], pending_edit.get("payload") or {})
                p_cid = str(p_payload.get("control_id") or "")
                p_ts = int(pending_edit.get("ts_ms") or 0)
                p_txt = str(p_payload.get("text") or "")
                if (
                    p_pkg == pkg
                    and p_cid == cid
                    and (ts_ms - p_ts) <= 12_000
                    and (txt.startswith(p_txt) or p_txt.startswith(txt) or (len(txt) <= 4 and ts_ms - p_ts <= 4000))
                ):
                    merged_ids = list(pending_edit.get("_merged_ids") or [pending_edit.get("id")])
                    if ev.get("id") is not None:
                        merged_ids.append(ev.get("id"))
                    ev["_merged_ids"] = merged_ids
                    pending_edit = ev
                    continue
                flush_edit()
            pending_edit = ev
            continue

        if et in ("click", "long_click", "window"):
            flush_edit()

        # 3. 过滤重复点击 / UI 壳子点击
        if et in ("click", "long_click", "selection"):
            ctrl = str(payload.get("control") or "").strip()
            if ctrl and _is_noise_text(pkg, ctrl, chrome) and not payload.get("timer_action"):
                continue
            click_key = (pkg, et, ctrl)
            if ctrl and click_key == last_click_key and (ts_ms - last_click_ts) <= 2000:
                continue
            last_click_key = click_key
            last_click_ts = ts_ms
            out.append(ev)
            continue

        # 4. 清洗 context 帧里的 UI 壳子和纯时间/数字噪音
        if et == "context":
            cleaned_payload = dict(payload)
            changed = False
            for field_name in ("texts", "added_texts"):
                raw_list = payload.get(field_name)
                if isinstance(raw_list, list):
                    kept = [
                        t.strip()
                        for t in raw_list
                        if isinstance(t, str) and not _is_noise_text(pkg, t, chrome)
                    ]
                    cleaned_payload[field_name] = kept
                    changed = True
            has_signal = bool(
                cleaned_payload.get("texts")
                or cleaned_payload.get("added_texts")
                or cleaned_payload.get("inputs")
                or cleaned_payload.get("timer_surface")
                or cleaned_payload.get("remaining_seconds") is not None
                or cleaned_payload.get("visible_options_minutes")
            )
            if not has_signal:
                continue
            if changed:
                ev["payload"] = cleaned_payload
            out.append(ev)
            continue

        # 5. scroll / window 保留给下游 Adapter 统计滚动频次与切窗边界
        out.append(ev)

    flush_edit()
    return out


def builtin_session_digest(
    events: Sequence[Mapping[str, Any]],
    context: dict[str, Any],
) -> list[dict[str, Any]]:
    """内置面向 Agent 阅读的紧凑应用会话摘要 Adapter（output_kind = session_digest）。"""
    sessions: list[dict[str, Any]] = []
    cur: dict[str, Any] | None = None
    # 跨会话 30 分钟内去重重复的列表置顶/常驻预览条目
    recent_text_seen: dict[tuple[str, str], int] = {}

    def start_session(pkg: str, ts_ms: int, ts_iso: str, eid: int | None) -> dict[str, Any]:
        return {
            "pkg": pkg,
            "start_ms": ts_ms,
            "end_ms": ts_ms,
            "start_iso": ts_iso,
            "end_iso": ts_iso,
            "raw_count": 0,
            "scrolls": 0,
            "edits": [],
            "clicks": [],
            "timers": [],
            "state_changes": [],
            "novel_texts": [],
            "_seen_texts": set(),
            "first_id": eid,
            "last_id": eid,
        }

    for ev in events:
        pkg = str(ev.get("package_name") or "")
        if not pkg or pkg == "com.google.android.apps.nexuslauncher":
            continue
        ts_ms = int(ev.get("ts_ms") or 0)
        ts_iso = str(ev.get("ts_iso") or "")
        et = str(ev.get("event_type") or "")
        eid_raw = ev.get("id")
        eid = int(eid_raw) if isinstance(eid_raw, int) and not isinstance(eid_raw, bool) else None
        merged_raw = ev.get("_merged_ids")
        merged_ids = [
            int(x) for x in merged_raw if isinstance(x, int) and not isinstance(x, bool)
        ] if isinstance(merged_raw, list) else []
        all_eids = [x for x in (*merged_ids, eid) if x is not None]
        payload_raw = ev.get("payload")
        payload = payload_raw if isinstance(payload_raw, Mapping) else {}

        if cur is None or cur["pkg"] != pkg or (ts_ms - cur["end_ms"]) > 180_000:
            if cur is not None:
                sessions.append(cur)
            cur = start_session(pkg, ts_ms, ts_iso, min(all_eids) if all_eids else None)

        cur["end_ms"] = ts_ms
        if ts_iso:
            cur["end_iso"] = ts_iso
        cur["raw_count"] += max(1, len(merged_ids))
        if all_eids:
            lo, hi = min(all_eids), max(all_eids)
            if cur["first_id"] is None or lo < cur["first_id"]:
                cur["first_id"] = lo
            if cur["last_id"] is None or hi > cur["last_id"]:
                cur["last_id"] = hi

        if et == "scroll":
            cur["scrolls"] += 1
            continue
        if et == "window":
            continue
        if et == "edit":
            txt = str(payload.get("text") or "").strip()
            if txt and (not cur["edits"] or cur["edits"][-1] != txt):
                cur["edits"].append(txt[:240])
            continue
        if et in ("click", "long_click", "selection"):
            ctrl = str(payload.get("control") or "").strip()
            if ctrl and (not cur["clicks"] or cur["clicks"][-1] != ctrl):
                cur["clicks"].append(ctrl[:140])
            if payload.get("timer_action"):
                cur["timers"].append(
                    {
                        "action": payload.get("timer_action"),
                        "minutes": payload.get("minutes"),
                        "at": ts_iso,
                    }
                )
            continue
        if et == "state":
            cur["state_changes"].append(
                {
                    "control": payload.get("control") or payload.get("control_id"),
                    "checked": payload.get("checked"),
                    "selected": payload.get("selected"),
                    "state": payload.get("state"),
                }
            )
            continue
        if et == "context":
            if (
                payload.get("timer_surface")
                or payload.get("remaining_seconds") is not None
                or payload.get("visible_options_minutes")
            ):
                cur["timers"].append(
                    {
                        "remaining_seconds": payload.get("remaining_seconds"),
                        "options": payload.get("visible_options_minutes"),
                        "at": ts_iso,
                    }
                )
            for key in ("texts", "added_texts"):
                vals = payload.get(key)
                if not isinstance(vals, list):
                    continue
                for raw_t in vals:
                    if not isinstance(raw_t, str):
                        continue
                    t = raw_t.strip()
                    if len(t) < 6:
                        continue
                    if _A11Y_UI_RE.search(t) and len(t) < 30:
                        continue
                    if t in cur["_seen_texts"]:
                        continue
                    prev_ts = recent_text_seen.get((pkg, t))
                    if prev_ts is not None and (ts_ms - prev_ts) < 30 * 60_000:
                        continue
                    recent_text_seen[(pkg, t)] = ts_ms
                    cur["_seen_texts"].add(t)
                    cur["novel_texts"].append(t[:140])

    if cur is not None:
        sessions.append(cur)

    result: list[dict[str, Any]] = []
    for s in sessions:
        dur_s = round(max(0.0, (s["end_ms"] - s["start_ms"]) / 1000.0), 1)
        if dur_s < 3.0 and not s["edits"] and not s["clicks"] and not s["timers"] and len(s["novel_texts"]) < 2:
            continue
        source_ids = [x for x in (s["first_id"], s["last_id"]) if x is not None]
        item: dict[str, Any] = {
            "kind": "session_digest",
            "app": s["pkg"],
            "start_iso": s["start_iso"],
            "end_iso": s["end_iso"],
            "duration_s": dur_s,
            "raw_count": s["raw_count"],
            "scrolls": s["scrolls"],
            "source_event_ids": source_ids,
        }
        if s["edits"]:
            item["edits"] = s["edits"][:20]
        if s["clicks"]:
            item["clicks"] = s["clicks"][:15]
        if s["timers"]:
            item["timers"] = s["timers"][:10]
        if s["state_changes"]:
            item["state_changes"] = s["state_changes"][:10]
        if s["novel_texts"]:
            item["novel_texts_total"] = len(s["novel_texts"])
            item["novel_texts"] = s["novel_texts"][:12]
        result.append(item)
    return result


def builtin_watch_sessions(
    events: Sequence[Mapping[str, Any]],
    context: dict[str, Any],
) -> list[dict[str, Any]]:
    """内置 Watch 宽类型事件 Adapter（output_kind = watch_event，默认不自动投递）。"""
    digests = builtin_session_digest(events, context)
    watch_source = str(context.get("watch_source") or "phone.behavior")
    items: list[dict[str, Any]] = []
    for d in digests:
        dur_s = float(d.get("duration_s") or 0.0)
        edits = cast(list[str], d.get("edits") or [])
        clicks = cast(list[str], d.get("clicks") or [])
        timers = cast(list[dict[str, Any]], d.get("timers") or [])
        novel = cast(list[str], d.get("novel_texts") or [])
        # 只把有实质行为的会话投影成 Watch 事件，避免短切屏噪音
        if dur_s < 20.0 and not edits and not timers and len(clicks) < 2:
            continue
        app = str(d["app"])
        src_ids = cast(list[int], d.get("source_event_ids") or [])
        id_span = f"{src_ids[0]}-{src_ids[-1]}" if src_ids else str(d.get("start_iso") or "")
        parts: list[str] = [f"停留 {int(dur_s)}s（滚动 {d.get('scrolls', 0)} 次）"]
        if edits:
            parts.append("输入：" + " / ".join(edits[:4]))
        if clicks:
            parts.append("点击：" + " / ".join(clicks[:4]))
        if timers:
            parts.append(f"定时线索：{len(timers)} 条")
        if novel:
            parts.append("页面要点：" + " | ".join(novel[:4]))
        items.append(
            {
                "kind": "watch_event",
                "source": watch_source,
                "title": f"{app} 活动（{int(dur_s)}s）",
                "text": "；".join(parts)[:1200],
                "url": "",
                "at": str(d.get("end_iso") or d.get("start_iso") or ""),
                "state": False,
                "key": f"phone:behavior:{app}:{id_span}",
                "tags": ["phone", "interaction", app],
                "data": d,
                "source_event_ids": src_ids,
            }
        )
    return items


_BUILTIN_FUNCTIONS: dict[str, Callable[[Sequence[Mapping[str, Any]], dict[str, Any]], list[dict[str, Any]]]] = {
    BUILTIN_DENOISE_ID: builtin_default_denoise,
    BUILTIN_DIGEST_ID: builtin_session_digest,
    BUILTIN_WATCH_SESSIONS_ID: builtin_watch_sessions,
}


def _default_builtins() -> list[PipelineModuleMeta]:
    return [
        PipelineModuleMeta(
            id=BUILTIN_DENOISE_ID,
            role="filter",
            enabled=True,
            order=100,
            output_kind="raw_events",
            description="内置通用无监督降噪：过滤进度条状态、按帧频自动抠除 UI 壳子、合并打字中间态与重复点击。",
            builtin=True,
            version=1,
        ),
        PipelineModuleMeta(
            id=BUILTIN_DIGEST_ID,
            role="adapter",
            enabled=True,
            order=100,
            output_kind="session_digest",
            emit_to_watch=False,
            description="内置 Agent 会话摘要视图：按应用会话聚合输入、点击、定时与页面新增内容，附带 source_event_ids 血缘。",
            builtin=True,
            version=1,
        ),
        PipelineModuleMeta(
            id=BUILTIN_WATCH_SESSIONS_ID,
            role="adapter",
            enabled=True,
            order=200,
            output_kind="watch_event",
            emit_to_watch=False,
            watch_source="phone.behavior",
            description="内置 Watch 宽类型事件适配器：将实质应用会话投影为 Watch 兼容事件（默认关闭投递，按需预览或开启）。",
            builtin=True,
            version=1,
        ),
    ]


def validate_watch_events(items: Sequence[Mapping[str, Any]]) -> list[str]:
    """校验 output_kind=watch_event 的输出是否满足 Watch 宽类型契约。"""
    errors: list[str] = []
    for idx, item in enumerate(items[:200]):
        source = str(item.get("source") or "").strip()
        title = str(item.get("title") or "").strip()
        text = str(item.get("text") or "").strip()
        key = str(item.get("key") or "").strip()
        if not source:
            errors.append(f"第 {idx} 项缺少非空 source")
        if not title and not text:
            errors.append(f"第 {idx} 项 title 和 text 不能同时为空")
        if not key:
            errors.append(f"第 {idx} 项缺少稳定去重标识 key")
        if len(errors) >= 5:
            break
    return errors


class StreamPipeline:
    """持久化管理 Filter/Adapter 责任链、隔离执行、离线回放测试与可选 Watch 投递。"""

    def __init__(self, data_root: Path) -> None:
        self._root = data_root / "stream_pipeline"
        self._root.mkdir(parents=True, exist_ok=True)
        self._modules_dir = self._root / "modules"
        self._modules_dir.mkdir(parents=True, exist_ok=True)
        self._registry_path = self._root / "registry.json"
        self._ensure_registry()

    def _ensure_registry(self) -> None:
        if self._registry_path.exists():
            return
        self._write_modules(_default_builtins())

    def _read_modules(self) -> list[PipelineModuleMeta]:
        if not self._registry_path.exists():
            modules = _default_builtins()
            self._write_modules(modules)
            return modules
        raw = json.loads(self._registry_path.read_text(encoding="utf-8"))
        modules: list[PipelineModuleMeta] = []
        seen: set[str] = set()
        for entry in raw.get("modules") or []:
            try:
                meta = PipelineModuleMeta.model_validate(entry)
                modules.append(meta)
                seen.add(meta.id)
            except ValidationError:
                continue
        # 补齐可能新增的内置模块
        for b in _default_builtins():
            if b.id not in seen:
                modules.append(b)
        modules.sort(key=lambda m: (0 if m.role == "filter" else 1, m.order, m.id))
        return modules

    def _write_modules(self, modules: Sequence[PipelineModuleMeta]) -> None:
        payload = {
            "schema_version": 1,
            "updated_at": datetime.now(UTC).isoformat(),
            "modules": [m.model_dump(mode="json") for m in modules],
        }
        tmp = self._registry_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, self._registry_path)

    def list_modules(self) -> dict[str, object]:
        modules = self._read_modules()
        return {
            "filters": [m.model_dump(mode="json") for m in modules if m.role == "filter"],
            "adapters": [m.model_dump(mode="json") for m in modules if m.role == "adapter"],
        }

    def get_module(self, module_id: str) -> PipelineModuleMeta | None:
        for m in self._read_modules():
            if m.id == module_id:
                return m
        return None

    def _module_file(self, module_id: str, version: int) -> Path:
        return self._modules_dir / module_id / f"v{version}.py"

    def show_code(self, module_id: str, version: int | None = None) -> tuple[bool, str]:
        meta = self.get_module(module_id)
        if meta is None:
            return False, f"未找到模块 {module_id!r}"
        if meta.builtin:
            return True, f"# 内置模块 {module_id}（role={meta.role}, output_kind={meta.output_kind}）\n# {meta.description}"
        ver = version if version is not None else meta.version
        path = self._module_file(module_id, ver)
        if not path.is_file():
            return False, f"未找到 {module_id!r} 的 v{ver} 源码"
        return True, path.read_text(encoding="utf-8")

    def history(self, module_id: str) -> tuple[bool, dict[str, object]]:
        meta = self.get_module(module_id)
        if meta is None:
            return False, {"error": f"未找到模块 {module_id!r}"}
        return True, {
            "id": meta.id,
            "role": meta.role,
            "active_version": meta.version,
            "builtin": meta.builtin,
            "versions": meta.notes,
        }

    def _run_custom_code(
        self,
        *,
        role: ModuleRole,
        code: str,
        events: Sequence[Mapping[str, Any]],
        context: Mapping[str, Any],
    ) -> tuple[bool, list[dict[str, Any]], str, float]:
        if len(code.encode("utf-8")) > _MAX_CODE_BYTES:
            return False, [], f"代码超过 {_MAX_CODE_BYTES} 字节上限", 0.0
        tmp_dir = self._root / ".tmp"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        tmp_file = tmp_dir / f"run_{os.getpid()}_{time.time_ns()}.py"
        t0 = time.monotonic()
        try:
            tmp_file.write_text(code, encoding="utf-8")
            stdin_data = json.dumps(
                {"events": list(events), "context": dict(context)},
                ensure_ascii=False,
                separators=(",", ":"),
            )
            proc = subprocess.run(
                [sys.executable, "-I", "-c", _RUNNER_WRAPPER, role, str(tmp_file)],
                input=stdin_data,
                capture_output=True,
                text=True,
                timeout=_SUBPROCESS_TIMEOUT_S,
                check=False,
            )
            elapsed_ms = round((time.monotonic() - t0) * 1000.0, 1)
            if proc.returncode != 0:
                err = (proc.stderr or proc.stdout or f"exit_code={proc.returncode}").strip()
                return False, [], err[-1200:], elapsed_ms
            if len(proc.stdout.encode("utf-8")) > _MAX_OUTPUT_BYTES:
                return False, [], f"输出超过 {_MAX_OUTPUT_BYTES} 字节上限", elapsed_ms
            parsed = json.loads(proc.stdout)
            if not isinstance(parsed, list):
                return False, [], "输出必须是 JSON 数组", elapsed_ms
            return True, cast(list[dict[str, Any]], parsed), "", elapsed_ms
        except subprocess.TimeoutExpired:
            elapsed_ms = round((time.monotonic() - t0) * 1000.0, 1)
            return False, [], f"执行超时（超过 {_SUBPROCESS_TIMEOUT_S}s）", elapsed_ms
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            elapsed_ms = round((time.monotonic() - t0) * 1000.0, 1)
            return False, [], f"执行失败：{exc}", elapsed_ms
        finally:
            try:
                tmp_file.unlink(missing_ok=True)
            except OSError:
                pass

    def _run_module(
        self,
        meta: PipelineModuleMeta,
        events: Sequence[Mapping[str, Any]],
        context: dict[str, Any],
    ) -> tuple[bool, list[dict[str, Any]], str, float]:
        t0 = time.monotonic()
        if meta.builtin:
            fn = _BUILTIN_FUNCTIONS.get(meta.id)
            if fn is None:
                return False, [], f"未知内置模块 {meta.id}", 0.0
            try:
                res = fn(events, context)
                elapsed_ms = round((time.monotonic() - t0) * 1000.0, 1)
                return True, res, "", elapsed_ms
            except (ValueError, TypeError, KeyError, RuntimeError) as exc:
                elapsed_ms = round((time.monotonic() - t0) * 1000.0, 1)
                return False, [], str(exc), elapsed_ms
        path = self._module_file(meta.id, meta.version)
        if not path.is_file():
            return False, [], f"缺少源码文件 {path.name}", 0.0
        code = path.read_text(encoding="utf-8")
        return self._run_custom_code(role=meta.role, code=code, events=events, context=context)

    def run_filters(
        self,
        raw_events: Sequence[Mapping[str, Any]],
        *,
        tz_name: str = "Asia/Shanghai",
        window_hours: float = 6.0,
        filter_ids: Sequence[str] | None = None,
    ) -> tuple[list[dict[str, Any]], dict[str, Any], list[dict[str, object]]]:
        modules = self._read_modules()
        if filter_ids is not None:
            by_id = {m.id: m for m in modules if m.role == "filter"}
            selected = [by_id[fid] for fid in filter_ids if fid in by_id]
        else:
            selected = [m for m in modules if m.role == "filter" and m.enabled]

        current: list[dict[str, Any]] = [dict(e) for e in raw_events]
        context: dict[str, Any] = {
            "tz": tz_name,
            "raw_count": len(raw_events),
            "window_hours": window_hours,
        }
        trace: list[dict[str, object]] = []
        for meta in selected:
            before = len(current)
            ok, next_events, err, elapsed_ms = self._run_module(meta, current, context)
            if not ok:
                trace.append(
                    {
                        "id": meta.id,
                        "status": "error",
                        "error": err,
                        "elapsed_ms": elapsed_ms,
                    }
                )
                continue
            current = next_events
            trace.append(
                {
                    "id": meta.id,
                    "status": "ok",
                    "in": before,
                    "out": len(current),
                    "elapsed_ms": elapsed_ms,
                }
            )
        context["filtered_count"] = len(current)
        return current, context, trace

    def run_view(
        self,
        raw_events: Sequence[Mapping[str, Any]],
        *,
        adapter_id: str = BUILTIN_DIGEST_ID,
        filter_ids: Sequence[str] | None = None,
        tz_name: str = "Asia/Shanghai",
        window_hours: float = 6.0,
    ) -> dict[str, object]:
        meta = self.get_module(adapter_id)
        if meta is None or meta.role != "adapter":
            return {"ok": False, "error": f"未找到 adapter {adapter_id!r}"}

        raw_bytes = len(json.dumps(list(raw_events), ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        filtered, context, filter_trace = self.run_filters(
            raw_events, tz_name=tz_name, window_hours=window_hours, filter_ids=filter_ids
        )
        if meta.watch_source:
            context["watch_source"] = meta.watch_source

        ok, items, err, elapsed_ms = self._run_module(meta, filtered, context)
        if not ok:
            return {
                "ok": False,
                "adapter": meta.id,
                "error": err,
                "filter_trace": filter_trace,
                "elapsed_ms": elapsed_ms,
            }
        out_bytes = len(json.dumps(items, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        ratio = round((out_bytes / raw_bytes) * 100.0, 2) if raw_bytes > 0 else 0.0
        return {
            "ok": True,
            "adapter": meta.id,
            "output_kind": meta.output_kind,
            "emit_to_watch": meta.emit_to_watch,
            "stats": {
                "raw_count": len(raw_events),
                "filtered_count": len(filtered),
                "output_count": len(items),
                "raw_bytes": raw_bytes,
                "output_bytes": out_bytes,
                "size_ratio_pct": ratio,
                "adapter_elapsed_ms": elapsed_ms,
            },
            "filter_trace": filter_trace,
            "items": items,
        }

    def test_code(
        self,
        *,
        role: ModuleRole,
        code: str,
        raw_events: Sequence[Mapping[str, Any]],
        output_kind: str = "custom",
        watch_source: str | None = None,
        tz_name: str = "Asia/Shanghai",
        window_hours: float = 6.0,
    ) -> dict[str, object]:
        raw_bytes = len(json.dumps(list(raw_events), ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        if role == "filter":
            base_events = [dict(e) for e in raw_events]
            context: dict[str, Any] = {
                "tz": tz_name,
                "raw_count": len(raw_events),
                "window_hours": window_hours,
            }
            filter_trace: list[dict[str, object]] = []
        else:
            base_events, context, filter_trace = self.run_filters(
                raw_events, tz_name=tz_name, window_hours=window_hours
            )
            if watch_source:
                context["watch_source"] = watch_source

        ok, items, err, elapsed_ms = self._run_custom_code(
            role=role, code=code, events=base_events, context=context
        )
        if not ok:
            return {
                "ok": False,
                "role": role,
                "error": err,
                "elapsed_ms": elapsed_ms,
                "raw_count": len(raw_events),
            }

        schema_errors: list[str] = []
        if role == "adapter" and output_kind == "watch_event":
            schema_errors = validate_watch_events(items)

        out_bytes = len(json.dumps(items, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        ratio = round((out_bytes / raw_bytes) * 100.0, 2) if raw_bytes > 0 else 0.0
        return {
            "ok": not schema_errors,
            "role": role,
            "output_kind": "raw_events" if role == "filter" else output_kind,
            "schema_errors": schema_errors,
            "stats": {
                "raw_count": len(raw_events),
                "input_count": len(base_events),
                "output_count": len(items),
                "raw_bytes": raw_bytes,
                "output_bytes": out_bytes,
                "size_ratio_pct": ratio,
                "elapsed_ms": elapsed_ms,
            },
            "filter_trace": filter_trace,
            "sample": items[:5],
        }

    def save_module(
        self,
        *,
        module_id: str,
        role: ModuleRole,
        code: str,
        raw_events: Sequence[Mapping[str, Any]],
        order: int = 200,
        output_kind: str = "custom",
        emit_to_watch: bool = False,
        watch_source: str | None = None,
        description: str = "",
        note: str = "",
        tz_name: str = "Asia/Shanghai",
        window_hours: float = 6.0,
    ) -> dict[str, object]:
        if not _MODULE_ID_RE.match(module_id) or module_id.startswith("builtin."):
            return {
                "ok": False,
                "error": "module_id 必须匹配 ^[a-z0-9][a-z0-9._-]{1,63}$ 且不能以 builtin. 开头",
            }
        effective_kind = "raw_events" if role == "filter" else output_kind
        effective_emit = bool(emit_to_watch) if (role == "adapter" and effective_kind == "watch_event") else False

        report = self.test_code(
            role=role,
            code=code,
            raw_events=raw_events,
            output_kind=effective_kind,
            watch_source=watch_source,
            tz_name=tz_name,
            window_hours=window_hours,
        )
        if not report.get("ok"):
            return {"ok": False, "error": "试跑未通过，未保存", "test_report": report}

        modules = self._read_modules()
        existing = next((m for m in modules if m.id == module_id), None)
        if existing is not None and existing.role != role:
            return {"ok": False, "error": f"已存在同 ID 但不同 role（{existing.role}）的模块"}

        next_version = 1 if existing is None else existing.version + 1
        mod_dir = self._modules_dir / module_id
        mod_dir.mkdir(parents=True, exist_ok=True)
        (mod_dir / f"v{next_version}.py").write_text(code, encoding="utf-8")

        now_iso = datetime.now(UTC).isoformat()
        notes = list(existing.notes) if existing is not None else []
        notes.append({"version": next_version, "at": now_iso, "note": note or "save"})

        new_meta = PipelineModuleMeta(
            id=module_id,
            role=role,
            enabled=True if existing is None else existing.enabled,
            order=order,
            output_kind=effective_kind,
            emit_to_watch=effective_emit,
            watch_source=watch_source,
            description=description or (existing.description if existing else ""),
            builtin=False,
            version=next_version,
            updated_at=now_iso,
            notes=notes[-30:],
        )
        updated = [m for m in modules if m.id != module_id]
        updated.append(new_meta)
        self._write_modules(updated)
        return {
            "ok": True,
            "saved": new_meta.model_dump(mode="json"),
            "test_report": report,
        }

    def configure_module(
        self,
        module_id: str,
        *,
        enabled: bool | None = None,
        order: int | None = None,
        emit_to_watch: bool | None = None,
        watch_source: str | None = None,
        version: int | None = None,
    ) -> dict[str, object]:
        modules = self._read_modules()
        target = next((m for m in modules if m.id == module_id), None)
        if target is None:
            return {"ok": False, "error": f"未找到模块 {module_id!r}"}

        updates: dict[str, Any] = {"updated_at": datetime.now(UTC).isoformat()}
        if enabled is not None:
            updates["enabled"] = enabled
        if order is not None:
            updates["order"] = order
        if emit_to_watch is not None:
            if emit_to_watch and (target.role != "adapter" or target.output_kind != "watch_event"):
                return {"ok": False, "error": "仅 output_kind='watch_event' 的 adapter 允许开启 emit_to_watch"}
            updates["emit_to_watch"] = emit_to_watch
        if watch_source is not None:
            updates["watch_source"] = watch_source
        if version is not None:
            if target.builtin:
                return {"ok": False, "error": "内置模块不支持版本回滚"}
            if not self._module_file(module_id, version).is_file():
                return {"ok": False, "error": f"未找到 v{version} 源码文件"}
            updates["version"] = version

        new_meta = target.model_copy(update=updates)
        updated = [new_meta if m.id == module_id else m for m in modules]
        self._write_modules(updated)
        return {"ok": True, "module": new_meta.model_dump(mode="json")}

    def remove_module(self, module_id: str) -> dict[str, object]:
        modules = self._read_modules()
        target = next((m for m in modules if m.id == module_id), None)
        if target is None:
            return {"ok": False, "error": f"未找到模块 {module_id!r}"}
        if target.builtin:
            return {"ok": False, "error": "内置模块不可删除，如需关闭请使用 disable"}
        updated = [m for m in modules if m.id != module_id]
        self._write_modules(updated)
        return {"ok": True, "removed": module_id}

    async def dispatch_watch_events(
        self,
        *,
        adapter_id: str,
        raw_events: Sequence[Mapping[str, Any]],
        watch_emit: Callable[..., Awaitable[str]] | None,
        dry_run: bool = False,
        tz_name: str = "Asia/Shanghai",
        window_hours: float = 6.0,
    ) -> dict[str, object]:
        meta = self.get_module(adapter_id)
        if meta is None or meta.role != "adapter":
            return {"ok": False, "error": f"未找到 adapter {adapter_id!r}"}
        if meta.output_kind != "watch_event":
            return {"ok": False, "error": f"adapter {adapter_id!r} 的 output_kind 是 {meta.output_kind!r}，不是 watch_event"}
        if not dry_run and not meta.emit_to_watch:
            return {
                "ok": False,
                "error": (
                    f"adapter {adapter_id!r} 当前 emit_to_watch=false（默认不向 Watch 投递）。"
                    "请先用 dry_run=true 预览，确认无噪音后再通过 configure 开启 emit_to_watch=true。"
                ),
            }

        view = self.run_view(raw_events, adapter_id=adapter_id, tz_name=tz_name, window_hours=window_hours)
        if not view.get("ok"):
            return view
        items = cast(list[dict[str, Any]], view.get("items") or [])
        errors = validate_watch_events(items)
        if errors:
            return {"ok": False, "error": "Watch 事件校验未通过", "schema_errors": errors}

        if dry_run:
            return {
                "ok": True,
                "dry_run": True,
                "adapter": adapter_id,
                "would_emit": len(items),
                "stats": view.get("stats"),
                "items": items[:20],
            }

        if watch_emit is None:
            return {"ok": False, "error": "当前实例未连接 Watch 事件入口（WATCH_EVENTS 不可用）"}

        emitted_ids: list[str] = []
        failed: list[str] = []
        for item in items:
            at_dt: datetime | None = None
            raw_at = str(item.get("at") or "").strip()
            if raw_at:
                try:
                    at_dt = datetime.fromisoformat(raw_at)
                except ValueError:
                    at_dt = None
            try:
                ev_id = await watch_emit(
                    str(item["source"]),
                    title=str(item.get("title") or ""),
                    text=str(item.get("text") or ""),
                    url=str(item.get("url") or ""),
                    at=at_dt,
                    state=bool(item.get("state", False)),
                    key=str(item.get("key") or ""),
                )
                emitted_ids.append(str(ev_id))
            except Exception as exc:  # noqa: BLE001 — Watch 投递异常隔离到单条失败列表
                failed.append(f"{item.get('key')}: {exc}")

        return {
            "ok": not failed,
            "dry_run": False,
            "adapter": adapter_id,
            "emitted": len(emitted_ids),
            "failed": failed[:10],
            "stats": view.get("stats"),
        }

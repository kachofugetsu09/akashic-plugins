"""Agent 可编程的手机交互流降噪 Filter 与多形态 Adapter 投影管线。

设计原则：
1. 原始流只追加不改写（events.sqlite3）；所有降噪与投影都是原始流上的可重放只读视图。
2. 责任链分层：
   - Filter (Raw -> Raw')：去噪、合并、抠除 UI 壳子，按 order 串行执行。
   - Adapter (Raw' -> Typed Items)：按消费方需要投影为多种输出形态：
     * "session_digest"：面向 Agent 阅读的高密度应用会话摘要（附 source_event_ids 血缘指针）。
     * "watch_event"：可被 Watch 接受的宽类型事件（对齐 source/title/text/url/at/state/key + 宽 data 字段，默认不自动投递）。
     * 任意自定义 output_kind（如 "habit_trace" / "topic_view"）：Agent 自定义结构。
3. 自定义模块通过独立子进程（Python / Shell）执行，带超时与输出体积上限保护，不污染主进程（与宿主 feed 脚本同属本机受信任执行模型）。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from collections import Counter, defaultdict
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, cast
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from .events import PhoneEventStore, QueryAdapter

WatchEmit = Callable[..., Awaitable[str]]

ModuleRole = Literal["filter", "adapter"]
ModuleRuntime = Literal["python", "shell"]

FILTERED_VIEW_ID = "filtered"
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
_SHELL_TIMEOUT_S = 30
_MAX_CODE_BYTES = 64 * 1024
_MAX_OUTPUT_BYTES = 32 * 1024 * 1024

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


def normalize_input_adapters(value: Sequence[QueryAdapter] | None) -> list[QueryAdapter] | None:
    """规范化 input_adapters：去重保序；空列表或仅 ['interaction'] 归约为 None（默认仅 interaction）。"""
    if value is None:
        return None
    deduped: list[QueryAdapter] = []
    for item in value:
        if item not in deduped:
            deduped.append(item)
    if not deduped or deduped == ["interaction"]:
        return None
    return deduped


def _safe_int(val: object) -> int:
    if isinstance(val, bool):
        return 0
    if isinstance(val, int):
        return val
    if isinstance(val, float):
        return int(val)
    if isinstance(val, str):
        try:
            return int(val)
        except ValueError:
            return 0
    return 0


class PipelineModuleMeta(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=2, max_length=64)
    role: ModuleRole
    runtime: ModuleRuntime = Field(
        default="python",
        description="执行运行时：python（定义 transform/adapt 函数）或 shell（类似 feed 脚本，最后一行输出 JSON）。",
    )
    enabled: bool = True
    order: int = Field(default=100, ge=0, le=10_000)
    output_kind: str = Field(
        default="raw_events",
        min_length=1,
        max_length=64,
        description="Filter 固定为 raw_events；Adapter 可为 session_digest / watch_event / 任意自定义类型。",
    )
    raw_input: bool = Field(default=False, description="Adapter 直接消费原始交互，跳过阅读 Filter")
    input_adapters: list[QueryAdapter] | None = Field(
        default=None,
        description=(
            "仅 adapter 生效：消费的原始手机事件类型列表（interaction / notification / media / foreground / appops / device）；"
            "省略时默认仅消费 interaction。"
        ),
    )
    auto_materialize: bool = Field(
        default=False,
        description="仅 adapter 生效：手机事件入库时是否自动增量落盘到 curated_events（filtered 过滤流默认自动流式落盘）。",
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

    @field_validator("input_adapters")
    @classmethod
    def _normalize_input_adapters(cls, value: list[QueryAdapter] | None) -> list[QueryAdapter] | None:
        return normalize_input_adapters(value)

    @model_validator(mode="after")
    def _validate_meta(self) -> PipelineModuleMeta:
        if self.role == "filter" and self.input_adapters is not None:
            raise ValueError("input_adapters 只适用于 Adapter（Filter 仅处理 interaction 流）")
        if self.builtin and self.input_adapters is not None:
            raise ValueError("内置会话模块仅支持 interaction 输入，跨源投影请使用自定义 Adapter")
        return self

    def resolved_input_adapters(self) -> tuple[QueryAdapter, ...]:
        return tuple(self.input_adapters) if self.input_adapters else ("interaction",)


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
    last_click_key: tuple[str, str, str, object] | None = None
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
        payload: dict[str, Any] = dict(cast(Mapping[str, Any], payload_raw)) if isinstance(payload_raw, Mapping) else {}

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
            click_key = (pkg, et, ctrl, payload.get("checked"))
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
    # 跨会话 30 分钟内去重重复的列表置顶/常驻预览条目（按设备与包名隔离）
    recent_text_seen: dict[tuple[str, str, str], int] = {}

    def start_session(dev: str, pkg: str, ts_ms: int, ts_iso: str, eid: int | None) -> dict[str, Any]:
        return {
            "device_id": dev,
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
            "changes": [],
            "_seen_texts": set(),
            "first_id": eid,
            "last_id": eid,
        }

    for ev in events:
        pkg = str(ev.get("package_name") or "")
        if not pkg or pkg == "com.google.android.apps.nexuslauncher":
            continue
        dev = str(ev.get("device_id") or "")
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
        payload = cast(Mapping[str, Any], payload_raw) if isinstance(payload_raw, Mapping) else {}

        if cur is None or cur["device_id"] != dev or cur["pkg"] != pkg or (ts_ms - cur["end_ms"]) > 180_000:
            if cur is not None:
                sessions.append(cur)
            cur = start_session(dev, pkg, ts_ms, ts_iso, min(all_eids) if all_eids else None)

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

        if et == "state" or isinstance(payload.get("checked"), bool):
            cur["state_changes"].append(
                {
                    "control": payload.get("control") or payload.get("control_id"),
                    "checked": payload.get("checked"),
                    "selected": payload.get("selected"),
                    "state": payload.get("state"),
                }
            )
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
        if et in ("context", "state"):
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
                    if key == "added_texts" and t:
                        cur["changes"].append(t[:140])
                    if len(t) < 6:
                        continue
                    if _A11Y_UI_RE.search(t) and len(t) < 30:
                        continue
                    if t in cur["_seen_texts"]:
                        continue
                    prev_ts = recent_text_seen.get((dev, pkg, t))
                    if prev_ts is not None and (ts_ms - prev_ts) < 30 * 60_000:
                        continue
                    recent_text_seen[(dev, pkg, t)] = ts_ms
                    cur["_seen_texts"].add(t)
                    cur["novel_texts"].append(t[:140])

    if cur is not None:
        sessions.append(cur)

    result: list[dict[str, Any]] = []
    for s in sessions:
        dur_s = round(max(0.0, (s["end_ms"] - s["start_ms"]) / 1000.0), 1)
        if dur_s < 3.0 and not s["edits"] and not s["clicks"] and not s["timers"] and not s["state_changes"] and not s["changes"] and len(s["novel_texts"]) < 2:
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
        if s["device_id"]:
            item["device_id"] = s["device_id"]
        if s["edits"]:
            item["edits"] = s["edits"][:20]
        if s["clicks"]:
            item["clicks"] = s["clicks"][:15]
        if s["timers"]:
            item["timers"] = s["timers"][:10]
        if s["state_changes"]:
            item["state_changes"] = s["state_changes"][-10:]
        if s["changes"]:
            item["added_texts"] = s["changes"][-12:]
        if s["novel_texts"]:
            item["novel_texts_total"] = len(s["novel_texts"])
            item["novel_texts"] = s["novel_texts"][-12:]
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
        changes = d.get("state_changes", [])
        if dur_s < 20.0 and not changes and not edits and not timers and len(clicks) < 2:
            continue
        app = str(d["app"])
        src_ids = cast(list[int], d.get("source_event_ids") or [])
        id_span = f"{src_ids[0]}-{src_ids[-1]}" if src_ids else str(d.get("start_iso") or "")
        parts: list[str] = []
        if changes:
            parts.append("状态变化：" + " / ".join(
                f"{str(v['control'] or '')[:70]} {str(v['state'] or '')[:40]} checked={v['checked']} selected={v['selected']}"
                for v in changes[-4:]
            ))
        if d.get("added_texts"):
            parts.append("页面增量：" + " | ".join(d["added_texts"][-3:]))
        parts.append(f"停留 {int(dur_s)}s（滚动 {d.get('scrolls', 0)} 次）")
        if edits:
            parts.append("输入：" + " / ".join(edits[:4]))
        if clicks:
            parts.append("点击：" + " / ".join(clicks[:4]))
        if timers:
            parts.append(f"定时线索：{len(timers)} 条")
        if novel and not d.get("added_texts"):
            parts.append("页面摘录：" + " | ".join(novel[-4:]))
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
    for idx, item in enumerate(items):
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


def _parse_iso_ms(val: object) -> int:
    if not isinstance(val, str) or not val.strip():
        return 0
    try:
        return int(datetime.fromisoformat(val.strip()).timestamp() * 1000)
    except ValueError:
        return 0


def _daily(items: Sequence[Mapping[str, Any]], raw: Sequence[Mapping[str, Any]], tz_name: str) -> dict[str, int]:
    zone = ZoneInfo(tz_name)
    timestamps = {row.get("id"): row.get("ts_ms") for row in raw}
    counts: Counter[str] = Counter()
    for item in items:
        ids: object = item.get("source_event_ids")
        stamp = timestamps.get(ids[-1]) if isinstance(ids, list) and ids and isinstance(ids[-1], int) else None
        stamp = stamp or item.get("ts_ms") or _parse_iso_ms(item.get("at") or item.get("end_iso"))
        try:
            day = datetime.fromtimestamp(stamp / 1000, zone).date().isoformat() if isinstance(stamp, int) and stamp > 0 else "unknown"
        except (OverflowError, OSError, ValueError):
            day = "unknown"
        counts[day] += 1
    return dict(counts)


class StreamPipeline:
    """持久化管理 Filter/Adapter 责任链、隔离执行、离线回放测试与可选 Watch 投递。"""

    def __init__(self, data_root: Path) -> None:
        self._data_root = data_root
        self._db_path = data_root / "events.sqlite3"
        self._root = data_root / "stream_pipeline"
        self._root.mkdir(parents=True, exist_ok=True)
        self._modules_dir = self._root / "modules"
        self._modules_dir.mkdir(parents=True, exist_ok=True)
        self._registry_path = self._root / "registry.json"
        self._registry_lock = threading.RLock()
        self._materialize_lock = threading.Lock()
        self._module_epochs: dict[str, int] = {}
        self._filter_chain_epoch: int = 0
        self._ensure_registry()

    def _ensure_registry(self) -> None:
        with self._registry_lock:
            if self._registry_path.exists():
                return
            self._write_modules(_default_builtins())

    def _read_modules(self) -> list[PipelineModuleMeta]:
        with self._registry_lock:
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

    @staticmethod
    def _serialize_module(meta: PipelineModuleMeta) -> dict[str, object]:
        data = meta.model_dump(mode="json")
        # 默认仅 interaction 的模块省略 input_adapters，保持与旧版注册表向后兼容。
        if data.get("input_adapters") is None:
            data.pop("input_adapters", None)
        return data

    def _write_modules(self, modules: Sequence[PipelineModuleMeta]) -> None:
        with self._registry_lock:
            payload = {
                "schema_version": 1,
                "updated_at": datetime.now(UTC).isoformat(),
                "modules": [self._serialize_module(m) for m in modules],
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

    def _module_file(self, module_id: str, version: int, runtime: ModuleRuntime = "python") -> Path:
        ext = "sh" if runtime == "shell" else "py"
        return self._modules_dir / module_id / f"v{version}.{ext}"

    def _find_module_file(
        self, module_id: str, version: int, preferred_runtime: ModuleRuntime = "python"
    ) -> tuple[Path | None, ModuleRuntime]:
        first_rt: ModuleRuntime = preferred_runtime
        second_rt: ModuleRuntime = "python" if preferred_runtime == "shell" else "shell"
        for rt in (first_rt, second_rt):
            candidate = self._module_file(module_id, version, rt)
            if candidate.is_file():
                return candidate, rt
        return None, preferred_runtime

    def show_code(self, module_id: str, version: int | None = None) -> tuple[bool, str]:
        meta = self.get_module(module_id)
        if meta is None:
            return False, f"未找到模块 {module_id!r}"
        if meta.builtin:
            return True, f"# 内置模块 {module_id}（role={meta.role}, output_kind={meta.output_kind}）\n# {meta.description}"
        ver = version if version is not None else meta.version
        path, _ = self._find_module_file(module_id, ver, meta.runtime)
        if path is None:
            return False, f"未找到 {module_id!r} 的 v{ver} 源码"
        return True, path.read_text(encoding="utf-8")

    def history(self, module_id: str) -> tuple[bool, dict[str, object]]:
        meta = self.get_module(module_id)
        if meta is None:
            return False, {"error": f"未找到模块 {module_id!r}"}
        return True, {
            "id": meta.id,
            "role": meta.role,
            "runtime": meta.runtime,
            "active_version": meta.version,
            "builtin": meta.builtin,
            "versions": meta.notes,
        }

    def _run_shell_code(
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
        input_file = tmp_dir / f"in_{os.getpid()}_{time.time_ns()}.json"
        t0 = time.monotonic()
        try:
            input_payload = {
                "events": list(events),
                "context": dict(context),
            }
            input_file.write_text(
                json.dumps(input_payload, ensure_ascii=False, separators=(",", ":")),
                encoding="utf-8",
            )
            env = dict(os.environ)
            env["PHONE_EVENTS_INPUT"] = str(input_file)
            env["PHONE_EVENTS_DB"] = str(self._db_path)
            env["PHONE_PIPELINE_ROLE"] = role
            env["PHONE_PIPELINE_VIEW"] = str(context.get("view_id") or "")
            shell_bin = shutil.which("bash") or "/bin/sh"
            flag = "-lc" if shell_bin.endswith("bash") else "-c"
            proc = subprocess.run(
                [shell_bin, flag, code],
                capture_output=True,
                text=True,
                timeout=_SHELL_TIMEOUT_S,
                check=False,
                env=env,
            )
            elapsed_ms = round((time.monotonic() - t0) * 1000.0, 1)
            if proc.returncode != 0:
                err = (proc.stderr or proc.stdout or f"exit_code={proc.returncode}").strip()
                return False, [], err[-1200:], elapsed_ms
            if len(proc.stdout.encode("utf-8")) > _MAX_OUTPUT_BYTES:
                return False, [], f"输出超过 {_MAX_OUTPUT_BYTES} 字节上限", elapsed_ms
            lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
            if not lines:
                return False, [], "shell 脚本未输出任何 JSON 行", elapsed_ms
            last_line = lines[-1]
            parsed = json.loads(last_line)
            if isinstance(parsed, list):
                for idx, item in enumerate(parsed):
                    if not isinstance(item, dict):
                        return False, [], f"最后一行 JSON 数组第 {idx} 项不是对象", elapsed_ms
                return True, cast(list[dict[str, Any]], parsed), "", elapsed_ms
            if isinstance(parsed, dict):
                status = str(parsed.get("status") or "ok").strip().lower()
                note = str(parsed.get("note") or parsed.get("error") or "").strip()
                if status == "error":
                    return False, [], note or "shell 脚本返回 status=error", elapsed_ms
                if status == "empty":
                    return True, [], "", elapsed_ms
                if status != "ok":
                    return False, [], f"不支持的 status={status!r}（仅允许 ok / empty / error）", elapsed_ms
                raw_items = parsed.get("items")
                if raw_items is None and "events" in parsed:
                    raw_items = parsed.get("events")
                if not isinstance(raw_items, list):
                    return False, [], "status=ok 时必须提供 items（或 events）数组", elapsed_ms
                for idx, item in enumerate(raw_items):
                    if not isinstance(item, dict):
                        return False, [], f"items 第 {idx} 项不是对象", elapsed_ms
                return True, cast(list[dict[str, Any]], raw_items), "", elapsed_ms
            return False, [], "最后一行必须是 JSON 数组或 {status, items} 对象", elapsed_ms
        except subprocess.TimeoutExpired:
            elapsed_ms = round((time.monotonic() - t0) * 1000.0, 1)
            return False, [], f"shell 脚本执行超时（超过 {_SHELL_TIMEOUT_S}s）", elapsed_ms
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            elapsed_ms = round((time.monotonic() - t0) * 1000.0, 1)
            return False, [], f"shell 脚本解析失败：{exc}", elapsed_ms
        finally:
            try:
                input_file.unlink(missing_ok=True)
            except OSError:
                pass

    def _run_custom_code(
        self,
        *,
        role: ModuleRole,
        code: str,
        events: Sequence[Mapping[str, Any]],
        context: Mapping[str, Any],
        runtime: ModuleRuntime = "python",
    ) -> tuple[bool, list[dict[str, Any]], str, float]:
        if runtime == "shell":
            return self._run_shell_code(role=role, code=code, events=events, context=context)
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
        path, effective_rt = self._find_module_file(meta.id, meta.version, meta.runtime)
        if path is None:
            return False, [], f"缺少源码文件 v{meta.version}", 0.0
        code = path.read_text(encoding="utf-8")
        return self._run_custom_code(
            role=meta.role, code=code, events=events, context=context, runtime=effective_rt
        )

    def run_filters(
        self,
        raw_events: Sequence[Mapping[str, Any]],
        *,
        tz_name: str = "Asia/Shanghai",
        window_hours: float = 6.0,
        filter_ids: Sequence[str] | None = None,
        filter_modules: Sequence[PipelineModuleMeta] | None = None,
    ) -> tuple[list[dict[str, Any]], dict[str, Any], list[dict[str, object]]]:
        if filter_modules is not None:
            selected = list(filter_modules)
        else:
            modules = self._read_modules()
            if filter_ids is not None:
                by_id = {m.id: m for m in modules if m.role == "filter"}
                selected = [by_id[fid] for fid in filter_ids if fid in by_id]
            else:
                selected = [m for m in modules if m.role == "filter" and m.enabled]

        context: dict[str, Any] = {
            "tz": tz_name,
            "raw_count": len(raw_events),
            "window_hours": window_hours,
            "db_path": str(self._db_path),
        }
        trace: list[dict[str, object]] = []
        if not selected:
            current: list[dict[str, Any]] = [dict(e) for e in raw_events]
            context["filtered_count"] = len(current)
            return current, context, trace

        # Filter 责任链面向 interaction 降噪；混入的 notification/media/foreground 等事件原样保留并按时间归并。
        interactions: list[dict[str, Any]] = []
        passthrough: list[dict[str, Any]] = []
        for raw in raw_events:
            ev = dict(raw)
            if str(ev.get("adapter") or "interaction") == "interaction":
                interactions.append(ev)
            else:
                passthrough.append(ev)

        if not interactions:
            context["filtered_count"] = len(passthrough)
            return passthrough, context, trace

        if passthrough:
            context["batch_raw_count"] = len(raw_events)
            context["raw_count"] = len(interactions)

        current = interactions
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
        if passthrough:
            current = sorted(
                current + passthrough,
                key=lambda e: (_safe_int(e.get("ts_ms")), _safe_int(e.get("id"))),
            )
        context["filtered_count"] = len(current)
        return current, context, trace

    def run_view(
        self,
        raw_events: Sequence[Mapping[str, Any]],
        *,
        adapter_id: str = BUILTIN_DIGEST_ID,
        adapter_meta: PipelineModuleMeta | None = None,
        filter_ids: Sequence[str] | None = None,
        filter_modules: Sequence[PipelineModuleMeta] | None = None,
        tz_name: str = "Asia/Shanghai",
        window_hours: float = 6.0,
        coverage: Mapping[str, object] | None = None,
        max_output_bytes: int | None = None,
    ) -> dict[str, object]:
        meta = adapter_meta if adapter_meta is not None else self.get_module(adapter_id)
        if meta is None or meta.role != "adapter":
            return {"ok": False, "error": f"未找到 adapter {adapter_id!r}"}

        raw_bytes = len(json.dumps(list(raw_events), ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
        filtered, context, filter_trace = self.run_filters(
            raw_events,
            tz_name=tz_name,
            window_hours=window_hours,
            filter_ids=[] if meta.raw_input else filter_ids,
            filter_modules=[] if meta.raw_input else filter_modules,
        )
        context["view_id"] = meta.id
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
        cov: dict[str, object] = dict(coverage) if coverage is not None else {
            "requested_since_hours": window_hours,
            "covered_start_iso": raw_events[0].get("ts_iso") if raw_events else None,
            "covered_end_iso": raw_events[-1].get("ts_iso") if raw_events else None,
            "raw_truncated": False,
            "items_truncated": False,
            "items_dropped": 0,
            "next_before_ts_ms": None,
        }
        kept_items = list(items)
        note: str | None = None

        def _build_payload(cur_items: list[dict[str, Any]], cur_note: str | None) -> dict[str, object]:
            cur_out_bytes = len(json.dumps(cur_items, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
            cur_ratio = round((cur_out_bytes / raw_bytes) * 100.0, 2) if raw_bytes > 0 else 0.0
            res: dict[str, object] = {
                "ok": True,
                "adapter": meta.id,
                "output_kind": meta.output_kind,
                "emit_to_watch": meta.emit_to_watch,
                "coverage": cov,
                "stats": {
                    "raw_count": len(raw_events),
                    "filtered_count": len(filtered),
                    "output_count": len(cur_items),
                    "raw_bytes": raw_bytes,
                    "output_bytes": cur_out_bytes,
                    "size_ratio_pct": cur_ratio,
                    "adapter_elapsed_ms": elapsed_ms,
                },
                "filter_trace": filter_trace,
                "items": cur_items,
            }
            if cur_note:
                res["note"] = cur_note
            return res

        def _page_hint() -> str:
            nxt_ts = cov.get("next_before_ts_ms")
            nxt_id = cov.get("next_before_id")
            if nxt_ts is not None and nxt_id is not None:
                return f"可传 before_ts_ms={nxt_ts}, before_id={nxt_id} 向前翻页，或缩小 since_hours / 指定 package_name"
            if nxt_ts is not None:
                return f"可传 before_ts_ms={nxt_ts} 向前翻页，或缩小 since_hours / 指定 package_name"
            return "可缩小 since_hours 或指定 package_name"

        payload = _build_payload(kept_items, note)
        if max_output_bytes is not None and max_output_bytes > 0:
            encoded_len = len(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
            if encoded_len > max_output_bytes and kept_items:
                # 保留最新的会话条目，用二分定位严格满足字节上限的最大尾部后缀（含 0 条兜底，保证不突破硬上限）
                budget = max(512, max_output_bytes - 512)
                lo, hi = 0, len(kept_items)
                best_slice: list[dict[str, Any]] = []
                while lo <= hi:
                    mid = (lo + hi) // 2
                    cand = kept_items[-mid:] if mid > 0 else []
                    cand_payload = _build_payload(
                        cand,
                        f"为适应响应大小上限（{max_output_bytes} 字节），已保留最新 {len(cand)} 条并裁剪较早 {len(kept_items) - len(cand)} 条；"
                        "如需补看更早时段，可传 before_ts_ms=9999999999999, before_id=999999999 向前翻页，或缩小 since_hours / 指定 package_name。",
                    )
                    cand_len = len(json.dumps(cand_payload, ensure_ascii=False).encode("utf-8"))
                    if cand_len <= budget:
                        best_slice = cand
                        lo = mid + 1
                    else:
                        hi = mid - 1
                dropped = len(kept_items) - len(best_slice)
                if dropped > 0:
                    kept_items = best_slice
                    cov["items_truncated"] = True
                    cov["items_dropped"] = dropped
                    if kept_items:
                        first_item = kept_items[0]
                        first_iso = first_item.get("start_iso") or first_item.get("ts_iso") or first_item.get("at")
                        if isinstance(first_iso, str) and first_iso:
                            cov["covered_start_iso"] = first_iso
                            first_ms = _parse_iso_ms(first_iso)
                            if first_ms > 1:
                                cov["next_before_ts_ms"] = first_ms - 1
                                cov["next_before_id"] = None
                        note = (
                            f"为适应响应大小上限（{max_output_bytes} 字节），已保留最新 {len(kept_items)} 条并裁剪较早 {dropped} 条；"
                            f"如需补看更早时段，{_page_hint()}。"
                        )
                    else:
                        cov["covered_start_iso"] = None
                        cov["covered_end_iso"] = None
                        note = (
                            f"单条摘要已超过响应大小上限（{max_output_bytes} 字节），已清空 {dropped} 条输出以避免超限；"
                            f"如需查看明细，请改用 phone_events(action='raw_range') 或{_page_hint()}。"
                        )
                    payload = _build_payload(kept_items, note)
        if cov.get("raw_truncated") and not note:
            payload["note"] = (
                f"时间窗内原始事件超过单次上限（{cov.get('raw_limit')} 条），已优先保留最新区间 "
                f"{cov.get('covered_start_iso')} ~ {cov.get('covered_end_iso')}；"
                f"如需补看更早时段，{_page_hint()}。"
            )
        return payload

    def test_code(
        self,
        *,
        role: ModuleRole,
        code: str,
        raw_events: Sequence[Mapping[str, Any]],
        raw_input: bool = False,
        runtime: ModuleRuntime = "python",
        output_kind: str = "custom",
        watch_source: str | None = None,
        filter_modules: Sequence[PipelineModuleMeta] | None = None,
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
                "db_path": str(self._db_path),
            }
            filter_trace: list[dict[str, object]] = []
        else:
            base_events, context, filter_trace = self.run_filters(
                raw_events,
                tz_name=tz_name,
                window_hours=window_hours,
                filter_ids=[] if raw_input else None,
                filter_modules=[] if raw_input else filter_modules,
            )
            if watch_source:
                context["watch_source"] = watch_source

        if any(t["status"] == "error" for t in filter_trace):
            return {"ok": False, "error": "前置 Filter 执行失败", "filter_trace": filter_trace}
        ok, items, err, elapsed_ms = self._run_custom_code(
            role=role, code=code, events=base_events, context=context, runtime=runtime
        )
        if not ok:
            return {
                "ok": False,
                "role": role,
                "runtime": runtime,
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
            "runtime": runtime,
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
            "daily": _daily(items, raw_events, tz_name),
        }

    def save_module(
        self,
        *,
        module_id: str,
        role: ModuleRole,
        code: str,
        raw_events: Sequence[Mapping[str, Any]],
        raw_input: bool | None = None,
        input_adapters: Sequence[QueryAdapter] | None = None,
        runtime: ModuleRuntime | None = None,
        order: int | None = None,
        output_kind: str | None = None,
        auto_materialize: bool | None = None,
        emit_to_watch: bool | None = None,
        test_report: dict[str, object] | None = None,
        expected_updated_at: str | None = None,
        expected_revision: tuple[object, ...] | None = None,
        expected_filter_revision: tuple[object, ...] | None = None,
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
        norm_input_adapters = normalize_input_adapters(input_adapters)
        if role == "filter" and norm_input_adapters is not None:
            return {"ok": False, "error": "input_adapters 只适用于 Adapter（Filter 仅处理 interaction 流）"}

        with self._registry_lock:
            modules_pre = self._read_modules()
            existing_pre = next((m for m in modules_pre if m.id == module_id), None)
            pre_revision = self._module_revision(module_id, existing_pre)
            pre_filter_modules = tuple(m for m in modules_pre if m.role == "filter" and m.enabled)
            pre_filter_revision = self._filter_chain_revision(modules_pre)
        if existing_pre is not None and existing_pre.role != role:
            return {"ok": False, "error": f"已存在同 ID 但不同 role（{existing_pre.role}）的模块"}

        effective_runtime: ModuleRuntime = (
            runtime if runtime is not None else (existing_pre.runtime if existing_pre else "python")
        )
        effective_kind = (
            "raw_events"
            if role == "filter"
            else (output_kind if output_kind is not None else (existing_pre.output_kind if existing_pre else "custom"))
        )
        effective_raw_input = (
            False
            if role == "filter"
            else (raw_input if raw_input is not None else (existing_pre.raw_input if existing_pre else False))
        )
        effective_order = order if order is not None else (existing_pre.order if existing_pre else 200)
        effective_watch_source = watch_source if watch_source is not None else (existing_pre.watch_source if existing_pre else None)
        if role == "adapter" and effective_kind == "watch_event":
            effective_emit = emit_to_watch if emit_to_watch is not None else (existing_pre.emit_to_watch if existing_pre else False)
        else:
            effective_emit = False
        effective_auto_mat = (
            False
            if role == "filter"
            else (
                auto_materialize
                if auto_materialize is not None
                else (existing_pre.auto_materialize if existing_pre else False)
            )
        )
        effective_input_adapters: list[QueryAdapter] | None = None
        if role == "adapter":
            if input_adapters is not None:
                effective_input_adapters = norm_input_adapters
            elif existing_pre is not None:
                effective_input_adapters = existing_pre.input_adapters

        report = test_report or self.test_code(
            raw_input=effective_raw_input,
            role=role,
            code=code,
            raw_events=raw_events,
            runtime=effective_runtime,
            output_kind=effective_kind,
            watch_source=effective_watch_source,
            filter_modules=pre_filter_modules,
            tz_name=tz_name,
            window_hours=window_hours,
        )
        if not report.get("ok"):
            return {"ok": False, "error": "试跑未通过，未保存", "test_report": report}

        with self._registry_lock:
            modules = self._read_modules()
            existing = next((m for m in modules if m.id == module_id), None)
            if existing is not None and existing.role != role:
                return {"ok": False, "error": f"已存在同 ID 但不同 role（{existing.role}）的模块"}
            if expected_revision is not None:
                if self._module_revision(module_id, existing) != expected_revision:
                    return {
                        "ok": False,
                        "error": f"保存被中止：模块 {module_id!r} 在回放校验期间已被并发修改，请重新保存。",
                    }
            elif expected_updated_at is not None:
                cur_updated = existing.updated_at if existing is not None else ""
                if cur_updated != expected_updated_at:
                    return {
                        "ok": False,
                        "error": f"保存被中止：模块 {module_id!r} 在回放校验期间已被并发修改，请重新保存。",
                    }
            elif test_report is None and self._module_revision(module_id, existing) != pre_revision:
                return {
                    "ok": False,
                    "error": f"保存被中止：模块 {module_id!r} 在试跑期间已被并发修改，请重新保存。",
                }

            old_adapters = existing.resolved_input_adapters() if existing is not None else ("interaction",)
            new_adapters = tuple(effective_input_adapters) if effective_input_adapters else ("interaction",)
            uses_filters = self._uses_interaction_filters(role, effective_raw_input, new_adapters)
            cur_filter_revision = self._filter_chain_revision(modules) if uses_filters else None
            if expected_filter_revision is not None:
                if cur_filter_revision != expected_filter_revision:
                    return {
                        "ok": False,
                        "error": "保存被中止：前置 Filter 链在回放校验期间已被并发修改，请重新保存。",
                    }
            elif test_report is None and uses_filters and cur_filter_revision != pre_filter_revision:
                return {
                    "ok": False,
                    "error": "保存被中止：前置 Filter 链在试跑期间已被并发修改，请重新保存。",
                }
            if (
                existing is not None
                and existing.enabled
                and existing.emit_to_watch
                and effective_emit
                and set(new_adapters) != set(old_adapters)
            ):
                return {
                    "ok": False,
                    "error": (
                        f"adapter {module_id!r} 正在向 Watch 增量投递，禁止原地变更 input_adapters；"
                        "请先关闭 emit_to_watch=false，修改后再重新开启（将从最新尾部起算，避免漏投或误确认）。"
                    ),
                }
            # 若调用方自带回放报告，确保并发更新没有让报告的输入集合与将写入的配置脱节
            report_adapters = report.get("input_adapters")
            if isinstance(report_adapters, list) and role == "adapter":
                if set(report_adapters) != set(new_adapters):
                    return {
                        "ok": False,
                        "error": (
                            f"保存被中止：回放校验使用的 input_adapters={report_adapters} 与当前目标配置 "
                            f"{list(new_adapters)} 不一致（可能发生并发修改），请重新保存。"
                        ),
                    }

            next_version = 1 if existing is None else existing.version + 1
            mod_dir = self._modules_dir / module_id
            mod_dir.mkdir(parents=True, exist_ok=True)
            self._module_file(module_id, next_version, effective_runtime).write_text(code, encoding="utf-8")

            now_iso = datetime.now(UTC).isoformat()
            notes = list(existing.notes) if existing is not None else []
            notes.append({"version": next_version, "runtime": effective_runtime, "at": now_iso, "note": note or "save"})

            new_meta = PipelineModuleMeta(
                id=module_id,
                role=role,
                runtime=effective_runtime,
                enabled=True if existing is None else existing.enabled,
                order=effective_order,
                output_kind=effective_kind,
                auto_materialize=effective_auto_mat,
                emit_to_watch=effective_emit,
                raw_input=effective_raw_input,
                input_adapters=effective_input_adapters,
                watch_source=effective_watch_source,
                description=description or (existing.description if existing else ""),
                builtin=False,
                version=next_version,
                updated_at=now_iso,
                notes=notes[-30:],
            )
            updated = [m for m in modules if m.id != module_id]
            updated.append(new_meta)
            self._activate(existing, new_meta)
            self._write_modules(updated)
            self._bump_module_epoch(module_id, role=role)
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
        raw_input: bool | None = None,
        input_adapters: Sequence[QueryAdapter] | None = None,
        auto_materialize: bool | None = None,
        emit_to_watch: bool | None = None,
        watch_source: str | None = None,
        version: int | None = None,
    ) -> dict[str, object]:
        with self._registry_lock:
            modules = self._read_modules()
            target = next((m for m in modules if m.id == module_id), None)
            if target is None:
                return {"ok": False, "error": f"未找到模块 {module_id!r}"}

            updates: dict[str, Any] = {"updated_at": datetime.now(UTC).isoformat()}
            if enabled is not None:
                updates["enabled"] = enabled
            if order is not None:
                updates["order"] = order
            if raw_input is not None:
                if target.role != "adapter":
                    return {"ok": False, "error": "raw_input 只适用于 Adapter"}
                updates["raw_input"] = raw_input
            if input_adapters is not None:
                if target.role != "adapter":
                    return {"ok": False, "error": "input_adapters 只适用于 Adapter"}
                norm = normalize_input_adapters(input_adapters)
                if target.builtin and norm is not None:
                    return {"ok": False, "error": "内置会话模块仅支持 interaction 输入，跨源投影请使用自定义 Adapter"}
                updates["input_adapters"] = norm
            if auto_materialize is not None:
                if auto_materialize and target.role != "adapter":
                    return {"ok": False, "error": "仅 adapter 允许配置 auto_materialize（filter 启用即自动流式落盘）"}
                updates["auto_materialize"] = auto_materialize
            if emit_to_watch is not None:
                if emit_to_watch and (target.role != "adapter" or target.output_kind != "watch_event"):
                    return {"ok": False, "error": "仅 output_kind='watch_event' 的 adapter 允许开启 emit_to_watch"}
                updates["emit_to_watch"] = emit_to_watch
            if watch_source is not None:
                updates["watch_source"] = watch_source
            if version is not None:
                if target.builtin:
                    return {"ok": False, "error": "内置模块不支持版本回滚"}
                ver_path, ver_rt = self._find_module_file(module_id, version, target.runtime)
                if ver_path is None:
                    return {"ok": False, "error": f"未找到 v{version} 源码文件"}
                updates["version"] = version
                updates["runtime"] = ver_rt

            try:
                new_meta = PipelineModuleMeta.model_validate({**target.model_dump(), **updates})
            except ValidationError as exc:
                return {"ok": False, "error": str(exc)}

            if (
                target.enabled
                and target.emit_to_watch
                and new_meta.enabled
                and new_meta.emit_to_watch
                and set(new_meta.resolved_input_adapters()) != set(target.resolved_input_adapters())
            ):
                return {
                    "ok": False,
                    "error": (
                        f"adapter {module_id!r} 正在向 Watch 增量投递，禁止原地变更 input_adapters；"
                        "请先关闭 emit_to_watch=false，修改后再重新开启（将从最新尾部起算，避免漏投或误确认）。"
                    ),
                }

            self._activate(target, new_meta)
            updated = [new_meta if m.id == module_id else m for m in modules]
            self._write_modules(updated)
            self._bump_module_epoch(module_id, role=target.role)
        return {"ok": True, "module": new_meta.model_dump(mode="json")}

    def remove_module(self, module_id: str) -> dict[str, object]:
        with self._registry_lock:
            modules = self._read_modules()
            target = next((m for m in modules if m.id == module_id), None)
            if target is None:
                return {"ok": False, "error": f"未找到模块 {module_id!r}"}
            if target.builtin:
                return {"ok": False, "error": "内置模块不可删除，如需关闭请使用 disable"}
            updated = [m for m in modules if m.id != module_id]
            self._write_modules(updated)
            self._bump_module_epoch(module_id, role=target.role)
        return {"ok": True, "removed": module_id}

    def _activate(self, old: PipelineModuleMeta | None, new: PipelineModuleMeta) -> None:
        # 只在从关闭转为开启时冻结起点。改代码、重建视图和端口重连都不能推进投递游标。
        if new.enabled and new.emit_to_watch and not (old and old.enabled and old.emit_to_watch):
            _ = self._delivery_offset(new.id, reset=True)

    def _bump_module_epoch(self, module_id: str, *, role: ModuleRole | None = None) -> None:
        self._module_epochs[module_id] = self._module_epochs.get(module_id, 0) + 1
        if role == "filter":
            self._filter_chain_epoch += 1

    @staticmethod
    def _uses_interaction_filters(role: ModuleRole, raw_input: bool, adapters: Sequence[str]) -> bool:
        return role == "adapter" and not raw_input and "interaction" in adapters

    def _filter_chain_revision(self, modules: Sequence[PipelineModuleMeta]) -> tuple[object, ...]:
        """提取 Filter 链完整修订号（含单调 _filter_chain_epoch，防止禁用->启用->禁用 ABA 变更漏检）。"""
        active = tuple(
            (m.id, m.version, m.order, m.updated_at, self._module_epochs.get(m.id, 0))
            for m in modules
            if m.role == "filter" and m.enabled
        )
        return (self._filter_chain_epoch, active)

    def _module_revision(self, module_id: str, meta: PipelineModuleMeta | None) -> tuple[object, ...]:
        """提取模块完整配置修订号（含进程内单调 epoch，防止同微秒 ABA 变更漏检）。"""
        epoch = self._module_epochs.get(module_id, 0)
        if meta is None:
            return (None, epoch)
        return (
            meta.enabled,
            meta.emit_to_watch,
            meta.version,
            meta.runtime,
            meta.raw_input,
            meta.watch_source,
            meta.output_kind,
            meta.order,
            meta.auto_materialize,
            frozenset(meta.resolved_input_adapters()),
            meta.updated_at,
            epoch,
        )

    def get_module_with_revision(self, module_id: str) -> tuple[PipelineModuleMeta | None, tuple[object, ...]]:
        with self._registry_lock:
            meta = self.get_module(module_id)
            return meta, self._module_revision(module_id, meta)

    def _delivery_revision(
        self,
        meta: PipelineModuleMeta,
        *,
        modules: Sequence[PipelineModuleMeta] | None = None,
    ) -> tuple[object, ...]:
        """提取影响投递语义的完整修订签名（含模块自身配置、单调 epoch，以及消费过滤交互流时的 Filter 链修订号）。"""
        filter_sig: tuple[object, ...] = ()
        if self._uses_interaction_filters(meta.role, meta.raw_input, meta.resolved_input_adapters()):
            all_mods = modules if modules is not None else self._read_modules()
            filter_sig = self._filter_chain_revision(all_mods)
        return (self._module_revision(meta.id, meta), filter_sig)

    def _is_delivery_unchanged(
        self,
        snapshot: PipelineModuleMeta,
        *,
        expected_rev: tuple[object, ...] | None = None,
    ) -> bool:
        with self._registry_lock:
            modules = self._read_modules()
            current = next((m for m in modules if m.id == snapshot.id), None)
            if current is None:
                return False
            target_rev = expected_rev if expected_rev is not None else self._delivery_revision(snapshot, modules=modules)
            return self._delivery_revision(current, modules=modules) == target_rev

    def _snapshot_delivery_targets(
        self, store: PhoneEventStore
    ) -> tuple[list[tuple[PipelineModuleMeta, int, tuple[object, ...], tuple[PipelineModuleMeta, ...]]], int]:
        """在同一注册表锁内取得活跃 Watch Adapter、各自投递游标、修订签名、冻结的 Filter 列表与全局尾部边界。"""
        with self._registry_lock:
            modules = self._read_modules()
            active = [
                m for m in modules
                if m.enabled and m.role == "adapter" and m.output_kind == "watch_event" and m.emit_to_watch
            ]
            active_filters = tuple(m for m in modules if m.role == "filter" and m.enabled)
            tail = store.stream_tail()
            targets = [
                (m, self._delivery_offset(m.id), self._delivery_revision(m, modules=modules), active_filters)
                for m in active
            ]
            return targets, tail

    def _ack_delivery_if_unchanged(
        self,
        snapshot: PipelineModuleMeta,
        ack_id: int,
        *,
        expected_rev: tuple[object, ...] | None = None,
    ) -> int | None:
        """在注册表锁下确认模块修订号完全未变更后再推进水位线，避免在线改配置时误确认。"""
        with self._registry_lock:
            modules = self._read_modules()
            current = next((m for m in modules if m.id == snapshot.id), None)
            if current is None:
                return None
            target_rev = expected_rev if expected_rev is not None else self._delivery_revision(snapshot, modules=modules)
            if self._delivery_revision(current, modules=modules) != target_rev:
                return None
            return self._delivery_offset(snapshot.id, ack=ack_id)

    def _delivery_offset(self, adapter: str, *, reset: bool = False, ack: int | None = None) -> int:
        with closing(sqlite3.connect(self._db_path, timeout=10)) as conn, conn:
            if ack is not None:
                _ = conn.execute("UPDATE watch_delivery SET last_raw_id=max(last_raw_id, ?) WHERE adapter=?", (ack, adapter))
                return ack
            if not reset:
                row = conn.execute("SELECT last_raw_id FROM watch_delivery WHERE adapter=?", (adapter,)).fetchone()
                if row:
                    return int(row[0])
            # 兼容升级前已经开启的模块，首次接入不发历史。
            _ = conn.execute("INSERT OR REPLACE INTO watch_delivery SELECT ?, COALESCE(MAX(id), 0) FROM events", (adapter,))
            return int(conn.execute("SELECT last_raw_id FROM watch_delivery WHERE adapter=?", (adapter,)).fetchone()[0])

    async def deliver_pending(self, store: PhoneEventStore, emit: WatchEmit | None) -> list[str]:
        errors: list[str] = []
        effective_batch_size = max(1, min(int(self.materialize_batch_size), 50_000))
        rescan_needed = False
        for _attempt in range(3):
            targets, tail = await asyncio.to_thread(self._snapshot_delivery_targets, store)
            if not targets:
                return errors
            rescan_needed = False
            for module, cursor, snap_rev, snap_filters in targets:
                try:
                    input_adapters = module.resolved_input_adapters()
                    while emit is not None and cursor < tail:
                        batch = await asyncio.to_thread(
                            store.query_stream_events,
                            adapters=input_adapters,
                            since_ms=0,
                            through_id=tail,
                            after_id=cursor,
                            order_by_id=True,
                            max_events=effective_batch_size,
                        )
                        if not batch:
                            # (cursor, tail] 之间无匹配本 adapter 的事件，校验配置未变后推进游标至 tail。
                            acked = await asyncio.to_thread(
                                self._ack_delivery_if_unchanged, module, tail, expected_rev=snap_rev
                            )
                            if acked is None:
                                rescan_needed = True
                                break
                            cursor = acked
                            break
                        high = cast(int, batch[-1]["id"])
                        batch_full = len(batch) >= effective_batch_size
                        batch.sort(key=lambda row: (_safe_int(row.get("ts_ms")), _safe_int(row.get("id"))))
                        # 投递前校验修订号，配置已变则立即中止旧批并触发重扫，避免错发
                        if not await asyncio.to_thread(self._is_delivery_unchanged, module, expected_rev=snap_rev):
                            rescan_needed = True
                            break
                        result = await self.dispatch_watch_events(
                            adapter_id=module.id,
                            adapter_meta=module,
                            filter_modules=snap_filters,
                            raw_events=batch,
                            watch_emit=emit,
                            tz_name=store.tz.key,
                            still_valid=lambda snap=module, rev=snap_rev: self._is_delivery_unchanged(
                                snap, expected_rev=rev
                            ),
                        )
                        if result.get("stale_config"):
                            rescan_needed = True
                            break
                        if not result.get("ok"):
                            errors.append(f"{module.id}: {result.get('error') or result.get('failed')}")
                            break
                        # 整批成功且配置未变才确认；不满一批说明 (cursor, tail] 已扫尽，直接推进到 tail。
                        ack_id = high if batch_full else tail
                        acked = await asyncio.to_thread(
                            self._ack_delivery_if_unchanged, module, ack_id, expected_rev=snap_rev
                        )
                        if acked is None:
                            rescan_needed = True
                            break
                        cursor = acked
                except Exception as exc:  # noqa: BLE001 — 单模块异常隔离，不阻断后续独立模块
                    errors.append(f"{module.id}: {exc}")
            if not rescan_needed or emit is None:
                break
        if rescan_needed and emit is not None:
            errors.append("stream_delivery: 模块配置连续变更导致重扫次数达上限，稍后重试")
        return errors

    async def dispatch_watch_events(
        self,
        *,
        adapter_id: str,
        adapter_meta: PipelineModuleMeta | None = None,
        filter_modules: Sequence[PipelineModuleMeta] | None = None,
        raw_events: Sequence[Mapping[str, Any]],
        watch_emit: Callable[..., Awaitable[str]] | None,
        dry_run: bool = False,
        tz_name: str = "Asia/Shanghai",
        window_hours: float = 6.0,
        still_valid: Callable[[], bool] | None = None,
    ) -> dict[str, object]:
        meta = adapter_meta if adapter_meta is not None else self.get_module(adapter_id)
        if meta is None or meta.role != "adapter":
            return {"ok": False, "error": f"未找到 adapter {adapter_id!r}"}
        if not meta.enabled:
            return {"ok": False, "error": f"adapter {adapter_id!r} 已禁用（enabled=false），请先启用后再投递"}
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

        if still_valid is not None and not await asyncio.to_thread(still_valid):
            return {
                "ok": False,
                "stale_config": True,
                "dry_run": dry_run,
                "adapter": adapter_id,
                "emitted": 0,
                "error": f"adapter {adapter_id!r} 配置在投递前已发生变化，已中止旧批投递",
            }

        view = await asyncio.to_thread(
            self.run_view,
            raw_events,
            adapter_id=adapter_id,
            adapter_meta=meta,
            filter_modules=filter_modules,
            tz_name=tz_name,
            window_hours=window_hours,
        )
        if not view.get("ok"):
            return view
        filter_trace = cast(list[dict[str, object]], view.get("filter_trace") or [])
        failed_filters = [t for t in filter_trace if t.get("status") == "error"]
        if failed_filters:
            return {
                "ok": False,
                "error": "前置 Filter 执行失败，已中止 Watch 投递以避免推送未过滤数据",
                "filter_trace": filter_trace,
            }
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
                "daily": _daily(items, raw_events, tz_name),
                "stats": view.get("stats"),
                "items": items[:20],
            }

        if watch_emit is None:
            return {"ok": False, "error": "当前实例未连接 Watch 事件入口（WATCH_EVENTS 不可用）"}

        emitted = 0
        failed: list[str] = []
        for item in items:
            if still_valid is not None and not await asyncio.to_thread(still_valid):
                return {
                    "ok": False,
                    "stale_config": True,
                    "dry_run": False,
                    "adapter": adapter_id,
                    "emitted": emitted,
                    "error": f"adapter {adapter_id!r} 配置在投递期间发生变化，已中止剩余旧批投递",
                }
            at_dt: datetime | None = None
            raw_at = str(item.get("at") or "").strip()
            if raw_at:
                try:
                    at_dt = datetime.fromisoformat(raw_at)
                except ValueError:
                    at_dt = None
            try:
                _ = await watch_emit(
                    str(item["source"]),
                    title=str(item.get("title") or ""),
                    text=str(item.get("text") or ""),
                    url=str(item.get("url") or ""),
                    at=at_dt,
                    state=bool(item.get("state", False)),
                    key=str(item.get("key") or ""),
                )
                emitted += 1
            except Exception as exc:  # noqa: BLE001 — Watch 投递异常隔离到单条失败列表
                failed.append(f"{item.get('key')}: {exc}")

        return {
            "ok": not failed,
            "dry_run": False,
            "adapter": adapter_id,
            "emitted": emitted,
            "daily": _daily(items, raw_events, tz_name),
            "items": items[:5],
            "failed": failed[:10],
            "stats": view.get("stats"),
        }

    # --- 过滤/投影结果落库与未过滤自动回退原始流 ---

    def has_active_filters(self) -> bool:
        return any(m.role == "filter" and m.enabled for m in self._read_modules())

    @staticmethod
    def _pipeline_hash_from_modules(
        modules: Sequence[PipelineModuleMeta], view_id: str = FILTERED_VIEW_ID
    ) -> str:
        active_filters = [
            {
                "id": m.id,
                "order": m.order,
                "version": m.version,
                "runtime": m.runtime,
                "builtin": m.builtin,
            }
            for m in modules
            if m.role == "filter" and m.enabled
        ]
        adapter_sig: dict[str, object] | None = None
        if view_id != FILTERED_VIEW_ID:
            adp = next((m for m in modules if m.id == view_id and m.role == "adapter"), None)
            if adp is not None:
                resolved = adp.resolved_input_adapters()
                if adp.raw_input or "interaction" not in resolved:
                    active_filters = []
                adapter_sig = {
                    "id": adp.id,
                    "version": adp.version,
                    "runtime": adp.runtime,
                    "builtin": adp.builtin,
                    "output_kind": adp.output_kind,
                    "watch_source": adp.watch_source,
                    "raw_input": adp.raw_input,
                }
                if adp.input_adapters is not None:
                    adapter_sig["input_adapters"] = sorted(adp.input_adapters)
                if adp.output_kind == "watch_event":
                    # watch_event 落库键按 (source, key) 编码，升级后定向触发旧 watch_event 视图重建，不影响其他视图
                    adapter_sig["item_key_v"] = 2
        blob = json.dumps(
            {"view_id": view_id, "filters": active_filters, "adapter": adapter_sig},
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]

    def pipeline_hash(self, view_id: str = FILTERED_VIEW_ID) -> str:
        return self._pipeline_hash_from_modules(self._read_modules(), view_id)

    @classmethod
    def _normalize_curated_row(
        cls,
        item: Mapping[str, Any],
        *,
        view_id: str,
        output_kind: str,
        idx: int,
        raw_ts_by_id: Mapping[int, int] | None = None,
    ) -> dict[str, Any]:
        # 提取血缘 ID 区间
        source_ids: list[int] = []
        raw_merged = item.get("_merged_ids")
        if isinstance(raw_merged, list):
            source_ids.extend(int(x) for x in raw_merged if isinstance(x, int))
        raw_src = item.get("source_event_ids")
        if isinstance(raw_src, list):
            source_ids.extend(int(x) for x in raw_src if isinstance(x, int))
        raw_id = item.get("id")
        if isinstance(raw_id, int):
            source_ids.append(raw_id)

        source_start_id = min(source_ids) if source_ids else 0
        source_end_id = max(source_ids) if source_ids else 0

        # 提取时间戳
        ts_ms = 0
        for key in ("ts_ms", "start_ts_ms"):
            v = item.get(key)
            if isinstance(v, int) and v > 0:
                ts_ms = v
                break
        if ts_ms == 0:
            ts_ms = _parse_iso_ms(
                item.get("start_iso") or item.get("start") or item.get("at") or item.get("ts_iso")
            )
        if ts_ms == 0 and raw_ts_by_id and source_start_id > 0:
            ts_ms = raw_ts_by_id.get(source_start_id, 0)
        if ts_ms == 0:
            ts_ms = int(time.time() * 1000)

        end_ts_ms = 0
        for key in ("end_ts_ms",):
            v = item.get(key)
            if isinstance(v, int) and v > 0:
                end_ts_ms = v
                break
        if end_ts_ms == 0:
            end_ts_ms = _parse_iso_ms(item.get("end_iso") or item.get("end"))
        if end_ts_ms == 0 and raw_ts_by_id and source_end_id > 0:
            end_ts_ms = raw_ts_by_id.get(source_end_id, 0)
        if end_ts_ms == 0:
            end_ts_ms = ts_ms

        pkg = str(item.get("package_name") or item.get("app") or item.get("package") or "")
        if not pkg and isinstance(item.get("data"), Mapping):
            pkg = str(item["data"].get("package") or item["data"].get("package_name") or "")
        ev_type = str(item.get("event_type") or item.get("kind") or item.get("source") or output_kind)
        summary = str(item.get("summary") or item.get("title") or item.get("text") or "")[:300]
        device_id = str(item.get("device_id") or "")

        if view_id == FILTERED_VIEW_ID and isinstance(raw_id, int):
            item_key = f"raw:{raw_id}"
        elif isinstance(item.get("key"), str) and str(item["key"]).strip():
            raw_key = str(item["key"]).strip()
            src_str = str(item.get("source") or "").strip()
            item_key = f"{src_str}\x1f{raw_key}" if (output_kind == "watch_event" and src_str) else raw_key
        elif source_start_id > 0:
            item_key = f"{output_kind}:{pkg}:{source_start_id}:{source_end_id}:{ts_ms}"
        else:
            digest = hashlib.sha256(
                json.dumps(item, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
            ).hexdigest()[:12]
            item_key = f"{output_kind}:{ts_ms}:{idx}:{digest}"

        return {
            "item_key": item_key,
            "output_kind": output_kind,
            "device_id": device_id,
            "ts_ms": ts_ms,
            "end_ts_ms": end_ts_ms,
            "package_name": pkg,
            "event_type": ev_type,
            "summary": summary,
            "source_start_id": source_start_id,
            "source_end_id": source_end_id,
            "source_ids": sorted(set(source_ids))[:64],
            "payload": dict(item),
        }

    def materialize(
        self,
        store: Any,
        *,
        view_id: str = FILTERED_VIEW_ID,
        since_hours: float = 24.0,
        rebuild: bool = False,
        package_name: str | None = None,
        device_id: str | None = None,
    ) -> dict[str, object]:
        """将当前过滤链（view_id='filtered'）或指定 Adapter 的产出持久化写入 curated_events 表。"""
        with self._materialize_lock:
            return self._materialize_locked(
                store,
                view_id=view_id,
                since_hours=since_hours,
                rebuild=rebuild,
                package_name=package_name,
                device_id=device_id,
            )

    def materialize_streaming(
        self,
        store: Any,
        *,
        lookback_hours: float = 24.0,
    ) -> dict[str, object]:
        """流式入库触发：增量落盘 filtered 过滤库与启用了 auto_materialize 的 Adapter 视图。"""
        modules = self._read_modules()
        has_filters = any(m.role == "filter" and m.enabled for m in modules)
        auto_adapters = [m.id for m in modules if m.role == "adapter" and m.enabled and m.auto_materialize]
        if not has_filters and not auto_adapters:
            return {"ok": True, "mode": "raw_passthrough", "views": []}

        targets: list[str] = []
        if has_filters:
            targets.append(FILTERED_VIEW_ID)
        targets.extend(auto_adapters)

        results: list[dict[str, object]] = []
        all_ok = True
        for vid in targets:
            res = self.materialize(store, view_id=vid, since_hours=lookback_hours, rebuild=False)
            results.append(res)
            if not res.get("ok"):
                all_ok = False
        return {"ok": all_ok, "mode": "streaming", "views": results}

    materialize_batch_size: int = 5000

    def _materialize_locked(
        self,
        store: Any,
        *,
        view_id: str = FILTERED_VIEW_ID,
        since_hours: float = 24.0,
        rebuild: bool = False,
        package_name: str | None = None,
        device_id: str | None = None,
    ) -> dict[str, object]:
        if package_name or device_id:
            return {
                "ok": False,
                "view_id": view_id,
                "error": (
                    "materialize 为全局流物化，不支持按 package_name/device_id 局部推进全局水位线；"
                    "请直接全量落盘，再通过 read_curated 传 package_name/device_id 按条件查询。"
                ),
            }

        modules = self._read_modules()
        adapter_meta: PipelineModuleMeta | None = None
        if view_id != FILTERED_VIEW_ID:
            adapter_meta = next((m for m in modules if m.id == view_id and m.role == "adapter"), None)
            if adapter_meta is None:
                return {"ok": False, "error": f"未找到 adapter {view_id!r}"}

        active_filters = [m for m in modules if m.role == "filter" and m.enabled]
        if view_id == FILTERED_VIEW_ID and not active_filters:
            cleared = store.clear_curated_view(FILTERED_VIEW_ID)
            return {
                "ok": True,
                "view_id": FILTERED_VIEW_ID,
                "mode": "raw_passthrough",
                "cleared_stale": cleared,
                "note": "当前没有启用的 Filter，读取 curated 时会直接回退使用原始 events 表，无需重复落库。",
            }

        p_hash = self._pipeline_hash_from_modules(modules, view_id)
        wm = store.get_pipeline_watermark(view_id)
        need_reset = rebuild or wm is None or str(wm.get("pipeline_hash") or "") != p_hash
        cursor_id: int | None = None if (need_reset or wm is None) else int(wm["last_raw_id"])
        batch_size = max(1, min(int(self.materialize_batch_size), 50_000))

        total_raw = 0
        total_filtered = 0
        total_written = 0
        total_stored = 0
        batches = 0
        last_max_id = cursor_id or 0
        last_filter_trace: list[dict[str, object]] = []
        output_kind = "filtered_event" if adapter_meta is None else adapter_meta.output_kind

        target_adapters = adapter_meta.resolved_input_adapters() if adapter_meta is not None else ("interaction",)
        batch_filters: Sequence[PipelineModuleMeta] = (
            [] if (adapter_meta is not None and (adapter_meta.raw_input or "interaction" not in target_adapters)) else active_filters
        )

        while True:
            # 严格按原始自增 id ASC 分页扫描，避免乱序补传超过单批上限时跳过事件
            raw_batch = store.query_stream_events(
                adapters=target_adapters,
                since_hours=since_hours,
                after_id=cursor_id,
                max_events=batch_size,
                order_by_id=True,
            )
            if not raw_batch:
                break

            batch_max_id = max(int(e["id"]) for e in raw_batch)
            # 批内按事件时间正序排齐后再喂给 Filter / Adapter
            raw_events = sorted(raw_batch, key=lambda e: (_safe_int(e.get("ts_ms")), _safe_int(e.get("id"))))

            filtered, context, filter_trace = self.run_filters(
                raw_events,
                tz_name=store.tz.key,
                window_hours=since_hours,
                filter_modules=batch_filters,
            )
            last_filter_trace = filter_trace
            failed_filters = [t for t in filter_trace if t.get("status") == "error"]
            if failed_filters:
                return {
                    "ok": False,
                    "view_id": view_id,
                    "error": f"Filter 执行失败（{failed_filters[0].get('id')}），已中止落盘且不推进水位线",
                    "filter_trace": filter_trace,
                }

            if adapter_meta is None:
                output_kind = "filtered_event"
                output_items: list[dict[str, Any]] = filtered
            else:
                context["view_id"] = view_id
                if adapter_meta.watch_source:
                    context["watch_source"] = adapter_meta.watch_source
                ok, adapted, err, _ = self._run_module(adapter_meta, filtered, context)
                if not ok:
                    return {
                        "ok": False,
                        "view_id": view_id,
                        "error": err,
                        "filter_trace": filter_trace,
                    }
                output_kind = adapter_meta.output_kind
                output_items = adapted

            raw_ts_by_id = {int(e["id"]): int(e["ts_ms"]) for e in raw_events if isinstance(e.get("id"), int)}
            normalized = [
                self._normalize_curated_row(
                    item, view_id=view_id, output_kind=output_kind, idx=i, raw_ts_by_id=raw_ts_by_id
                )
                for i, item in enumerate(output_items)
            ]
            # 提交前核对配置未在物化期间变化，避免把旧配置产出写入新哈希下
            if self.pipeline_hash(view_id) != p_hash:
                return {
                    "ok": False,
                    "view_id": view_id,
                    "error": "管线配置在物化期间发生变化，已中止落盘以防脏写，请重试。",
                }
            counts = store.upsert_curated_events(
                view_id,
                normalized,
                last_raw_id=batch_max_id,
                pipeline_hash=p_hash,
                raw_processed=len(raw_events),
                reset=(need_reset and batches == 0),
            )
            batches += 1
            total_raw += len(raw_events)
            total_filtered += len(filtered)
            total_written += counts["written"]
            total_stored = counts["total_stored"]
            last_max_id = batch_max_id
            cursor_id = batch_max_id
            if len(raw_batch) < batch_size:
                break

        if batches == 0:
            if need_reset:
                store.clear_curated_view(view_id)
            out: dict[str, object] = {
                "ok": True,
                "view_id": view_id,
                "rebuilt": need_reset,
                "raw_processed": 0,
                "written": 0,
                "pipeline_hash": p_hash,
                "watermark": store.get_pipeline_watermark(view_id),
            }
            if not need_reset:
                out["incremental_note"] = "增量物化仅扫描 last_raw_id 之后的新事件；如需扩大更早历史时间窗，请传 rebuild=true。"
            return out

        out = {
            "ok": True,
            "view_id": view_id,
            "output_kind": output_kind,
            "rebuilt": need_reset,
            "batches": batches,
            "raw_processed": total_raw,
            "filtered_count": total_filtered,
            "written": total_written,
            "total_stored": total_stored,
            "last_raw_id": last_max_id,
            "pipeline_hash": p_hash,
            "filter_trace": last_filter_trace,
        }
        if not need_reset:
            out["incremental_note"] = "增量物化仅扫描 last_raw_id 之后的新事件；如需扩大更早历史时间窗，请传 rebuild=true。"
        return out

    @staticmethod
    def _wrap_raw_fallback(ev: Mapping[str, Any]) -> dict[str, object]:
        eid = int(ev.get("id") or 0)
        return {
            "origin": "raw_fallback",
            "id": eid,
            "event_id": str(ev.get("event_id") or ""),
            "device_id": str(ev.get("device_id") or ""),
            "adapter": str(ev.get("adapter") or ""),
            "event_type": str(ev.get("event_type") or ""),
            "ts_ms": int(ev.get("ts_ms") or 0),
            "ts_iso": str(ev.get("ts_iso") or ""),
            "package_name": str(ev.get("package_name") or ""),
            "title": str(ev.get("title") or ""),
            "summary": str(ev.get("summary") or ""),
            "source_event_ids": [eid, eid] if eid > 0 else [],
            "payload": ev.get("payload") if isinstance(ev.get("payload"), Mapping) else {},
        }

    def read_curated(
        self,
        store: Any,
        *,
        view_id: str = FILTERED_VIEW_ID,
        adapter: str | None = None,
        package_name: str | None = None,
        device_id: str | None = None,
        since_hours: float = 24.0,
        limit: int = 50,
        auto_materialize: bool = False,
    ) -> dict[str, object]:
        """读取已落库的过滤/投影事件；未做过滤、未落库或尚未同步的尾部事件自动回退使用原始 event。"""
        def _validate_view_adapter(vid: str, adapters: tuple[str, ...], req_adapter: str | None) -> dict[str, object] | None:
            if req_adapter is None:
                return None
            if req_adapter not in adapters:
                return {
                    "ok": False,
                    "error": f"视图 {vid!r} 订阅的是 {list(adapters)}，不包含 adapter={req_adapter!r}",
                }
            if len(adapters) > 1:
                return {
                    "ok": False,
                    "error": f"视图 {vid!r} 为跨源视图（{list(adapters)}），不支持按单一 adapter={req_adapter!r} 拆分读取",
                }
            return None

        modules = self._read_modules()
        if view_id == FILTERED_VIEW_ID:
            # 1. 默认 filtered 视图仅过滤 interaction；显式查询其他 adapter 直接回退原始流
            if adapter is not None and adapter != "interaction":
                raw = store.query_stream_events(
                    adapter=adapter,
                    package_name=package_name,
                    device_id=device_id,
                    since_hours=since_hours,
                    max_events=limit,
                    newest_first=True,
                )
                items = [self._wrap_raw_fallback(e) for e in raw]
                return {
                    "ok": True,
                    "view_id": view_id,
                    "adapter": adapter,
                    "input_adapters": [adapter],
                    "mode": "raw_fallback",
                    "fallback_reason": "unfiltered_adapter",
                    "curated_count": 0,
                    "raw_fallback_count": len(items),
                    "items": items,
                }
            # 2. 若请求默认 filtered 视图且当前没有启用任何 Filter，直接回退原始 interaction event
            if not any(m.role == "filter" and m.enabled for m in modules):
                raw = store.query_stream_events(
                    adapter="interaction",
                    package_name=package_name,
                    device_id=device_id,
                    since_hours=since_hours,
                    max_events=limit,
                    newest_first=True,
                )
                items = [self._wrap_raw_fallback(e) for e in raw]
                return {
                    "ok": True,
                    "view_id": view_id,
                    "adapter": "interaction",
                    "input_adapters": ["interaction"],
                    "mode": "raw_fallback",
                    "fallback_reason": "no_active_filters",
                    "curated_count": 0,
                    "raw_fallback_count": len(items),
                    "items": items,
                }
            view_adapters: tuple[str, ...] = ("interaction",)
        else:
            view_meta = next((m for m in modules if m.id == view_id and m.role == "adapter"), None)
            if view_meta is None:
                return {"ok": False, "error": f"未找到 adapter {view_id!r}"}
            view_adapters = view_meta.resolved_input_adapters()
            err = _validate_view_adapter(view_id, view_adapters, adapter)
            if err is not None:
                return err

        if auto_materialize:
            mat = self.materialize(
                store,
                view_id=view_id,
                since_hours=since_hours,
            )
            if not mat.get("ok"):
                return mat
            modules = self._read_modules()
            if view_id != FILTERED_VIEW_ID:
                refreshed = next((m for m in modules if m.id == view_id and m.role == "adapter"), None)
                if refreshed is None:
                    return {"ok": False, "error": f"未找到 adapter {view_id!r}"}
                view_adapters = refreshed.resolved_input_adapters()
                err = _validate_view_adapter(view_id, view_adapters, adapter)
                if err is not None:
                    return err

        adapter_label = view_adapters[0] if len(view_adapters) == 1 else "multi"
        p_hash = self._pipeline_hash_from_modules(modules, view_id)
        wm, curated, tail_raw = store.read_curated_snapshot(
            view_id=view_id,
            expected_pipeline_hash=p_hash,
            adapters=view_adapters,
            package_name=package_name,
            device_id=device_id,
            since_hours=since_hours,
            limit=limit,
        )
        if wm is None or str(wm.get("pipeline_hash") or "") != p_hash:
            reason = "not_materialized" if wm is None else "pipeline_changed"
            items = [self._wrap_raw_fallback(e) for e in tail_raw]
            return {
                "ok": True,
                "view_id": view_id,
                "adapter": adapter_label,
                "input_adapters": list(view_adapters),
                "mode": "raw_fallback",
                "fallback_reason": reason,
                "curated_count": 0,
                "raw_fallback_count": len(items),
                "watermark": wm,
                "items": items,
            }

        tail_items = [self._wrap_raw_fallback(e) for e in tail_raw]

        def _ts_key(row: dict[str, object]) -> int:
            val = row.get("ts_ms")
            return val if isinstance(val, int) else 0

        merged: list[dict[str, object]] = list(curated) + tail_items
        merged.sort(key=_ts_key)
        if len(merged) > limit:
            merged = merged[-limit:]

        cur_cnt = sum(1 for x in merged if x.get("origin") == "curated")
        raw_cnt = sum(1 for x in merged if x.get("origin") == "raw_fallback")
        mode = "hybrid" if (cur_cnt > 0 and raw_cnt > 0) else ("curated" if cur_cnt > 0 else "raw_fallback")
        return {
            "ok": True,
            "view_id": view_id,
            "adapter": adapter_label,
            "input_adapters": list(view_adapters),
            "mode": mode,
            "curated_count": cur_cnt,
            "raw_fallback_count": raw_cnt,
            "watermark": wm,
            "items": merged,
        }

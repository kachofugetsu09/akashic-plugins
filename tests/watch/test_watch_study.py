"""Watch study loop、行为规律本与上下文裁剪鲁棒性回归测试。"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from plugins.models.contract import CHAT_MODELS, MODEL_CATALOG, ChatModelSelection
from plugins.programmatic.contract import PROGRAMMATIC
from plugins.watch import loops, panel, patterns, runtime
from plugins.watch.settings import Config
from plugins.watch.watcher import Files

CST = timezone(timedelta(hours=8))


def _sample_patterns_doc() -> str:
    return """# 行为规律研究记录

## P001 晚间刷短视频后入睡更晚
- 状态：候选
- 类型：行为关联
- 更新：2026-12-10
- 复验：2026-12-28
- 适用：工作日 23:00 后
- 证据：12-03..12-10 共 n=8
- 限制：样本偏少
- 反例：12-08 未延迟
- 竞争解释：1) 屏幕蓝光；2) 当晚本就兴奋
- 可改变的判断：深夜不轻推长内容
- 下次验证：12-28 对比新窗口

## P002 考前夜间高频玩肉鸽游戏
- 状态：受质疑
- 类型：行为关联
- 更新：2026-12-12
- 复验：2026-12-20
- 适用：距考试 ≤5 天
- 证据：n=4 天里 3 天夜间开局
- 限制：与周末混杂
- 反例：12-15 未玩
- 竞争解释：1) 考前逃避；2) 常规周末放松
- 可改变的判断：考前夜间看到开局不直接贴标签
- 下次验证：对照非考前周末

## P003 睡前听书经常忘记定时
- 状态：初步成立
- 类型：时间策略
- 更新：2026-12-11
- 复验：2026-12-15
- 适用：23:30 后播客/听书播放
- 证据：近 10 晚中 6 晚连续播超 90 分钟
- 限制：部分夜晚自动停播
- 反例：12-13 手动定时 30 分钟
- 竞争解释：1) 忘记定时；2) 故意整夜播
- 可改变的判断：超 60 分钟且心率下降时留意
- 下次验证：看新一周 7 晚
"""


def test_parse_patterns_panel_and_priority_clipping() -> None:
    doc = _sample_patterns_doc()
    entries = patterns.parse_patterns(doc)
    assert [e.id for e in entries] == ["P001", "P002", "P003"]
    assert entries[2].status == "初步支持"  # 初步成立归一化为初步支持

    summary = patterns.parse_patterns_for_panel(doc, date(2026, 12, 16))
    assert summary["total"] == 3
    assert summary["due_recheck"] == 1  # P003 已过 12-15

    # 严格预算下必须优先保留「受质疑」(P002) 和「已到期复验」(P003)，而不是按文件顺序只留 P001
    clipped = patterns.clip_patterns_for_context(doc, limit=420, today=date(2026, 12, 16))
    assert "P002" in clipped
    assert "P003" in clipped
    assert clipped.index("P002") < clipped.index("P003")


def test_panel_reads_patterns_into_ledger(tmp_path: Path) -> None:
    watch_dir = tmp_path / "watch"
    watch_dir.mkdir()
    (watch_dir / "patterns.md").write_text(_sample_patterns_doc(), encoding="utf-8")
    ledger = panel.read_ledger(watch_dir, date(2026, 12, 16))
    assert ledger["counts"]["patterns"] == 3  # type: ignore[index]
    assert ledger["patterns"]["due_recheck"] == 1  # type: ignore[index]


def test_clip_profile_preserves_recent_section_and_long_single_line() -> None:
    long_history = "## 长期的\n" + "\n".join(f"- 长期条目 {i}：" + "甲" * 120 for i in range(80))
    long_recent = "## 这阵子的\n- 近期核心状态：" + "乙" * 2600
    full = f"{long_history}\n\n{long_recent}"
    clipped = runtime._clip_profile(full, limit=2500)
    assert len(clipped) <= 2500
    assert "## 这阵子的" in clipped
    assert "近期核心状态" in clipped


def test_clip_orders_preserves_sections_timing_rules_and_no_duplicates() -> None:
    wake_lines = [f"- [2026-12-20 09:00] 到点提醒事项 {i}：" + ("短" if i % 2 else "很长很长的说明" * 18) for i in range(25)]
    note_lines = [f"- 普通留意事项 {i}：" + "丙" * 120 for i in range(25)]
    note_lines.append("- 开口时机：深夜 01:00 后非紧急不推送（依据：历史沉默率）")
    note_lines.append("- Fitbit 睡眠概率 0.5-0.75 且心率未降时按静息校准，不直接判入睡")
    text = "# 嘱托\n\n## 叫醒我\n" + "\n".join(wake_lines) + "\n\n## 留意\n" + "\n".join(note_lines)

    clipped = runtime._clip_orders(text, limit=1800)
    assert len(clipped) <= 1800
    assert "## 叫醒我" in clipped
    assert "## 留意" in clipped
    assert "开口时机：深夜 01:00 后非紧急不推送" in clipped
    assert "Fitbit 睡眠概率" in clipped
    # 校验回补逻辑不会重复同一行
    lines = [ln for ln in clipped.splitlines() if ln.startswith("- [2026-12-20")]
    assert len(lines) == len(set(lines))


def test_extract_guidance_prefers_approved_timing() -> None:
    orders = (
        "## 留意\n"
        "- 开口时机：未批准的脏规则\n"
        "- 测量口径：Fitbit 静息段需结合心率校准\n"
    )
    out = runtime._extract_guidance(orders, approved_timing=["- 开口时机：已批准的正式规则"])
    assert "已批准的正式规则" in out
    assert "未批准的脏规则" not in out
    assert "Fitbit 静息段" in out


def test_files_read_bounded_scan_timing_rules_and_root_boundary(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    (ws / "watch").mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("top-secret", encoding="utf-8")

    # 越出工作区的 root 会被忽略
    files = Files(ws, ("watch", "../outside"))
    assert files.read_bounded("../outside/secret.txt") is None
    assert files.scan_timing_rules("../outside/secret.txt") is None

    # 不存在的文件返回 []
    assert files.scan_timing_rules("watch/WATCH.md") == []

    # 超长 >270KB 且包含 Unicode 行分隔符 \u2028 的 WATCH.md 也能完整扫出尾部开口时机
    filler = "- 普通条目 " + ("丁" * 500) + "\n"
    big_doc = "## 叫醒我\n" + (filler * 600) + "\n## 留意\n- 普通留意\u2028- 开口时机：尾部真实规则\n"
    assert len(big_doc.encode("utf-8")) > 270_000
    (ws / "watch" / "WATCH.md").write_text(big_doc, encoding="utf-8")
    scanned = files.scan_timing_rules("watch/WATCH.md")
    assert scanned == ["- 开口时机：尾部真实规则"]

    # read_bounded 可读出超出 20KB 但不超 max_bytes 的文本
    bounded = files.read_bounded("watch/WATCH.md", max_bytes=80_000)
    assert bounded is not None and len(bounded) > 20_000 and len(bounded) < len(big_doc)


def test_study_daily_chain_and_shorthand_override(tmp_path: Path) -> None:
    watch_dir = tmp_path / "watch"
    specs, warnings = loops.load_loops(watch_dir, date(2026, 12, 16))
    assert not warnings
    study_spec = next(s for s in specs if s.name == "study")
    assert study_spec.enabled is True
    assert study_spec.schedule == "after:explore"
    assert study_spec.reasoning_effort == "high"

    now = datetime(2026, 12, 16, 5, 10, tzinfo=CST)
    today = "2026-12-16"
    recent_ideate = {"ideate": now.isoformat()}
    # explore 完成后轮到 study，study 完成后轮到 memory
    due_study = loops.due_loops(specs, loop_days={"curate": today, "explore": today}, loop_last=recent_ideate, now=now, review_at="05:00")
    assert [s.name for s in due_study] == ["study"]
    due_memory = loops.due_loops(
        specs, loop_days={"curate": today, "explore": today, "study": today}, loop_last=recent_ideate, now=now, review_at="05:00"
    )
    assert [s.name for s in due_memory] == ["memory"]
    # review_at=off 时整条日链（含 study）都不自动触发
    assert loops.due_loops(specs, loop_days={"curate": today, "explore": today}, loop_last={}, now=now, review_at="off") == []

    # 简写覆写省略正文时自动继承内置正文与 reasoning_effort，传 inherit 则清除覆写
    (watch_dir / "loops").mkdir(parents=True)
    (watch_dir / "loops" / "study.md").write_text(
        "---\nname: study\nenabled: true\nschedule: manual\nreasoning_effort: inherit\n---\n",
        encoding="utf-8",
    )
    specs2, warnings2 = loops.load_loops(watch_dir, date(2026, 12, 16))
    assert not warnings2
    study2 = next(s for s in specs2 if s.name == "study")
    assert study2.source == "override"
    assert study2.reasoning_effort is None
    assert "跨源" in study2.body


@dataclass
class _FakeCaps:
    supported_reasoning_efforts: tuple[str, ...]


@dataclass
class _FakeModelDesc:
    model_id: str
    capabilities: _FakeCaps


@dataclass
class _FakeSnap:
    role_bindings: dict[str, str]
    models: tuple[_FakeModelDesc, ...]


class _FakeCatalog:
    def __init__(self, snap: _FakeSnap, *, reject: bool = False) -> None:
        self._snap = snap
        self._reject = reject

    def snapshot(self) -> _FakeSnap:
        return self._snap

    def validate_chat_selection(self, sel: ChatModelSelection) -> ChatModelSelection:
        if self._reject:
            raise ValueError("unsupported effort")
        return sel


class _FakeChatModels:
    def __init__(self, base: ChatModelSelection) -> None:
        self._base = base

    async def resolve(self, *_args: Any, **_kwargs: Any) -> ChatModelSelection:
        return self._base


class _FakeRuntimeRef:
    def __init__(self, workspace: Path) -> None:
        self.workspace = workspace


class _FakeCtx:
    def __init__(self, workspace: Path, *, chat_models: Any, catalog: Any, programmatic: Any = None) -> None:
        self.workspace = workspace
        self.runtime = _FakeRuntimeRef(workspace)
        self.data_root = workspace / "plugin-data" / "watch-test"
        self.data_root.mkdir(parents=True, exist_ok=True)
        self._services = {
            CHAT_MODELS: chat_models,
            MODEL_CATALOG: catalog,
            PROGRAMMATIC: programmatic,
        }

    def workspace_root(self, name: str) -> Path:
        root = self.workspace / name
        root.mkdir(parents=True, exist_ok=True)
        return root

    def plugin_data_dir(self) -> Path:
        data = self.workspace / "plugin-data" / "watch-test"
        data.mkdir(parents=True, exist_ok=True)
        return data

    def require(self, key: Any) -> Any:
        return self._services[key]

    def report_incident(self, *_args: Any, **_kwargs: Any) -> None:
        return None


@pytest.mark.asyncio
async def test_resolve_loop_model_validates_and_falls_back(tmp_path: Path) -> None:
    ws = tmp_path
    (ws / "watch").mkdir()
    cfg = Config(target="akashic:test")
    base = ChatModelSelection(model_id="m-strong", reasoning_effort=None)

    # 1) 支持 high 时保留 high
    snap_ok = _FakeSnap(
        role_bindings={"default": "m-strong"},
        models=(_FakeModelDesc("m-strong", _FakeCaps(("low", "medium", "high"))),),
    )
    rt_ok = runtime.Runtime(_FakeCtx(ws, chat_models=_FakeChatModels(base), catalog=_FakeCatalog(snap_ok)), cfg)  # type: ignore[arg-type]
    specs, _ = loops.load_loops(ws / "watch", date(2026, 12, 16))
    study_spec = next(s for s in specs if s.name == "study")
    sel, eff = await rt_ok._resolve_loop_model(study_spec)
    assert sel.model_id == "m-strong" and sel.reasoning_effort == "high" and eff == "high"

    # 2) 能力列表为空时回退基础配置
    snap_empty = _FakeSnap(
        role_bindings={"default": "m-strong"},
        models=(_FakeModelDesc("m-strong", _FakeCaps(())),),
    )
    rt_empty = runtime.Runtime(_FakeCtx(ws, chat_models=_FakeChatModels(base), catalog=_FakeCatalog(snap_empty)), cfg)  # type: ignore[arg-type]
    sel2, eff2 = await rt_empty._resolve_loop_model(study_spec)
    assert sel2 == base and eff2 is None

    # 3) validate 抛错时回退基础配置
    rt_rej = runtime.Runtime(_FakeCtx(ws, chat_models=_FakeChatModels(base), catalog=_FakeCatalog(snap_ok, reject=True)), cfg)  # type: ignore[arg-type]
    sel3, eff3 = await rt_rej._resolve_loop_model(study_spec)
    assert sel3 == base and eff3 is None


@pytest.mark.asyncio
async def test_study_runs_via_standard_agent_loop_and_tracks_patterns(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws = tmp_path
    watch_dir = ws / "watch"
    (watch_dir / "loops").mkdir(parents=True)
    (watch_dir / "loops" / "study.md").write_text(
        "---\nname: study\nenabled: true\nschedule: manual\n---\n",
        encoding="utf-8",
    )
    cfg = Config(target="akashic:test")
    base = ChatModelSelection(model_id="m-strong", reasoning_effort=None)
    snap = _FakeSnap(
        role_bindings={"default": "m-strong"},
        models=(_FakeModelDesc("m-strong", _FakeCaps(("low", "high"))),),
    )
    rt = runtime.Runtime(_FakeCtx(ws, chat_models=_FakeChatModels(base), catalog=_FakeCatalog(snap)), cfg)  # type: ignore[arg-type]
    monkeypatch.setattr(rt, "_save", AsyncMock())
    monkeypatch.setattr(rt, "_turns", AsyncMock(return_value=[]))
    monkeypatch.setattr(rt, "_user_state", AsyncMock(return_value="正常"))

    captured: dict[str, Any] = {}

    async def fake_run_agent_detail(
        now: datetime,
        kind: str,
        prompt: str,
        label: str,
        *,
        model_selection: ChatModelSelection | None = None,
        **_kwargs: Any,
    ) -> tuple[str, bool, str]:
        captured["kind"] = kind
        captured["prompt"] = prompt
        captured["model_selection"] = model_selection
        (watch_dir / "patterns.md").write_text(_sample_patterns_doc(), encoding="utf-8")
        return "complete", False, "programmatic:watch-test-loop-study"

    monkeypatch.setattr(rt, "_run_agent_detail", fake_run_agent_detail)

    now = datetime(2026, 12, 16, 14, 0, tzinfo=CST)
    specs, warnings = loops.load_loops(watch_dir, now.date())
    study_spec = next(s for s in specs if s.name == "study")
    status = await rt._execute_loop(
        now,
        study_spec,
        orders=[],
        specs=specs,
        warnings=warnings,
        manual=True,
        chain_day="2026-12-16",
        run_id="run-study-1",
    )
    assert status == "complete"
    assert captured["kind"] == "loop-study"
    assert captured["model_selection"].reasoning_effort == "high"
    assert "watch/patterns.md" in captured["prompt"]
    last = rt.state.loop_runs["study"][-1]
    assert last["session"] == "programmatic:watch-test-loop-study"
    assert last["changed"] == ["watch/patterns.md"]
    assert last["effective"] is True

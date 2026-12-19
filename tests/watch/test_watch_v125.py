"""Watch 1.25.0 四刀最小改造回归测试：
1. 撤除跨环写墙（所有后台 Loop 均享有 free_rules=True 且自动存档 WATCH.md 快照）
2. schedule: once / once YYYY-MM-DD HH:MM 一次性专注 Loop 解析、同链涌现执行、自动退役与失败 3 次兜底退役
3. orders.next_due / loops.next_due_at / Runtime._next_sleep_seconds 动态提前唤醒
4. questions.stats 停用假阴性「没动静」改按 watch/timeline/ 推后发声统计 + render_ledger 新列
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from plugins.models.contract import CHAT_MODELS, MODEL_CATALOG, ChatModelSelection
from plugins.programmatic.contract import PROGRAMMATIC
from plugins.watch import loops, orders as watch_orders, questions, runtime
from plugins.watch.settings import Config

CST = timezone(timedelta(hours=8))


@dataclass
class _FakeCaps:
    supported_reasoning_efforts: tuple[str, ...] = ("low", "medium", "high")


@dataclass
class _FakeModelDesc:
    model_id: str
    capabilities: _FakeCaps


@dataclass
class _FakeSnap:
    role_bindings: dict[str, str]
    models: tuple[_FakeModelDesc, ...]


class _FakeChatModels:
    def __init__(self, sel: ChatModelSelection) -> None:
        self._sel = sel

    async def resolve(self, *_args: Any, **_kwargs: Any) -> ChatModelSelection:
        return self._sel


class _FakeCatalog:
    def __init__(self, snap: _FakeSnap) -> None:
        self._snap = snap

    def snapshot(self) -> _FakeSnap:
        return self._snap

    def validate_chat_selection(self, sel: ChatModelSelection) -> ChatModelSelection:
        return sel


class _FakeRuntimeEnv:
    def __init__(self, ws: Path) -> None:
        self.workspace = ws


class _FakeCtx:
    def __init__(self, ws: Path) -> None:
        self.runtime = _FakeRuntimeEnv(ws)
        self.data_root = ws / "plugin-data"
        self.data_root.mkdir(parents=True, exist_ok=True)
        self._chat = _FakeChatModels(ChatModelSelection(model_id="m-strong", reasoning_effort=None))
        self._cat = _FakeCatalog(_FakeSnap({"default": "m-strong"}, (_FakeModelDesc("m-strong", _FakeCaps()),)))
        self.incidents: list[tuple[str, str]] = []

    def workspace_root(self, sub: str) -> Path:
        root = self.runtime.workspace / sub
        root.mkdir(parents=True, exist_ok=True)
        return root

    def require(self, token: Any) -> Any:
        if token is CHAT_MODELS:
            return self._chat
        if token is MODEL_CATALOG:
            return self._cat
        if token is PROGRAMMATIC:
            return object()
        raise KeyError(token)

    def report_incident(self, code: str, msg: str) -> None:
        self.incidents.append((code, msg))


def test_once_schedule_validation_due_and_retire(tmp_path: Path) -> None:
    assert loops.validate_schedule("once") is True
    assert loops.validate_schedule("once 2026-12-20 09:30") is True
    assert loops.validate_schedule("once 2026-12-20T09:30") is True
    assert loops.validate_schedule("once 2026-02-30 09:30") is False
    assert loops.validate_schedule("once 2026-12-20 25:00") is False
    assert loops.validate_schedule("once tomorrow") is False

    watch_dir = tmp_path / "watch"
    loops_dir = watch_dir / "loops"
    loops_dir.mkdir(parents=True)

    imm = loops_dir / "deep_check.md"
    imm.write_text(
        "---\nname: deep_check\nlabel: 一次性深挖\nschedule: once\ncontext: [patterns]\n---\n\n查清周五早归原因。\n",
        encoding="utf-8",
    )
    sched = loops_dir / "verify_later.md"
    sched.write_text(
        "---\nname: verify_later\nlabel: 定时一次性验证\nschedule: \"once 2026-12-19 16:30\"\nenabled: true\n---\n\n检查效果。\n",
        encoding="utf-8",
    )

    t_before = datetime(2026, 12, 19, 16, 20, tzinfo=CST)
    specs, warnings = loops.load_loops(watch_dir, t_before.date())
    assert not warnings
    due1 = [s.name for s in loops.due_loops(specs, loop_days={}, loop_last={}, now=t_before, review_at="off")]
    assert "deep_check" in due1
    assert "verify_later" not in due1

    t_after = datetime(2026, 12, 19, 16, 31, tzinfo=CST)
    due2 = [s.name for s in loops.due_loops(specs, loop_days={}, loop_last={}, now=t_after, review_at="off")]
    assert "deep_check" in due2
    assert "verify_later" in due2

    # retire_once_loop 保留正文并把 enabled 置为 false（无 enabled 行自动补入）
    assert loops.retire_once_loop(imm) is True
    assert loops.retire_once_loop(sched) is True
    assert "enabled: false" in imm.read_text(encoding="utf-8")
    assert "查清周五早归原因。" in imm.read_text(encoding="utf-8")
    assert "enabled: false" in sched.read_text(encoding="utf-8")

    specs_after, _ = loops.load_loops(watch_dir, t_after.date())
    due3 = [s.name for s in loops.due_loops(specs_after, loop_days={}, loop_last={}, now=t_after, review_at="off")]
    assert "deep_check" not in due3
    assert "verify_later" not in due3


def test_orders_next_due_and_watch_md_snapshot(tmp_path: Path) -> None:
    content = (
        "# 值班嘱托\n\n## 叫醒我\n"
        "- [到 2026-12-25] [2026-12-19 16:25] 短时预约检查听书定时\n"
        "- [到 2026-12-25] [工作日 22:45] [长期] 兜底时间日志\n"
        "- [到 2026-12-18] [2026-12-19 16:21] 已过期不应唤醒\n\n"
        "## 留意\n"
    )
    parsed = watch_orders.parse(content)
    after = datetime(2026, 12, 19, 16, 10, tzinfo=CST)
    now = datetime(2026, 12, 19, 16, 20, tzinfo=CST)
    nxt = watch_orders.next_due(parsed, after, now)
    assert nxt == datetime(2026, 12, 19, 16, 25, tzinfo=CST)

    # 已逾期在 (after, now] 应返回 now
    now_late = datetime(2026, 12, 19, 16, 26, tzinfo=CST)
    assert watch_orders.next_due(parsed, after, now_late) == now_late

    # 周六晚上只剩工作日 22:45 -> 跳到下周一 2026-12-21 22:45
    only_weekday = watch_orders.parse("## 叫醒我\n- [到 2026-12-30] [工作日 22:45] 兜底\n")
    sat = datetime(2026, 12, 19, 23, 0, tzinfo=CST)
    assert watch_orders.next_due(only_weekday, sat, sat) == datetime(2026, 12, 21, 22, 45, tzinfo=CST)

    # WATCH.md 自动快照存档与去重
    watch_dir = tmp_path / "watch"
    watch_dir.mkdir()
    (watch_dir / "WATCH.md").write_text(content, encoding="utf-8")
    h1 = loops.snapshot_watch_md(watch_dir, "", now)
    assert h1
    snaps1 = list((watch_dir / ".history").glob("WATCH-*.md"))
    assert len(snaps1) == 1
    assert loops.snapshot_watch_md(watch_dir, h1, now) == h1
    assert len(list((watch_dir / ".history").glob("WATCH-*.md"))) == 1
    (watch_dir / "WATCH.md").write_text(content + "- 新增一条\n", encoding="utf-8")
    h2 = loops.snapshot_watch_md(watch_dir, h1, now + timedelta(seconds=10))
    assert h2 != h1
    assert len(list((watch_dir / ".history").glob("WATCH-*.md"))) == 2


@pytest.mark.asyncio
async def test_runtime_next_sleep_dynamic_and_cross_loop_free_rules(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws = tmp_path
    watch_dir = ws / "watch"
    (watch_dir / "loops").mkdir(parents=True)
    (watch_dir / "WATCH.md").write_text(
        "# 值班嘱托\n\n## 叫醒我\n"
        "- [到 2026-12-25] [2026-12-19 16:21] 检查定时\n\n"
        "## 留意\n- [到 2027-01-10] 开口时机：常规晚间\n",
        encoding="utf-8",
    )
    cfg = Config(target="akashic:test", interval_minutes=10, review_at="off")
    rt = runtime.Runtime(_FakeCtx(ws), cfg)  # type: ignore[arg-type]
    monkeypatch.setattr(rt, "_save", AsyncMock())
    monkeypatch.setattr(rt, "_turns", AsyncMock(return_value=[]))
    monkeypatch.setattr(rt, "_user_state", AsyncMock(return_value="正常"))

    now = datetime(2026, 12, 19, 16, 20, 15, tzinfo=CST)
    rt.state.orders_checked = datetime(2026, 12, 19, 16, 10, tzinfo=CST).isoformat()
    # 距离 16:21:00 还有 45s -> 返回 46s（远短于默认 600s）
    sleep_s = await rt._next_sleep_seconds(now)
    assert 45.0 <= sleep_s <= 47.0

    # 验证非 meta 的 study Loop 调用 _run_agent_detail 时享有 free_rules=True 且自动存档 WATCH.md
    captured_free: dict[str, Any] = {}

    async def fake_run_detail(*_args: Any, **kwargs: Any) -> tuple[str, bool, str]:
        captured_free["free_rules"] = kwargs.get("free_rules")
        (watch_dir / "WATCH.md").write_text(
            "# 值班嘱托\n\n## 叫醒我\n- [到 2026-12-25] 周五 19:00 补日志\n\n## 留意\n",
            encoding="utf-8",
        )
        return "complete", False, "programmatic:watch-test-study"

    monkeypatch.setattr(rt, "_run_agent_detail", fake_run_detail)
    specs, warnings = loops.load_loops(watch_dir, now.date())
    study_spec = next(s for s in specs if s.name == "study")
    status = await rt._execute_loop(
        now, study_spec, orders=[], specs=specs, warnings=warnings, manual=True, chain_day="2026-12-19"
    )
    assert status == "complete"
    assert captured_free["free_rules"] is True
    # 执行前、执行后共留下 2 份 WATCH.md 快照
    assert len(list((watch_dir / ".history").glob("WATCH-*.md"))) == 2


@pytest.mark.asyncio
async def test_once_loop_auto_retires_on_complete_and_after_3_failures(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    ws = tmp_path
    watch_dir = ws / "watch"
    loops_dir = watch_dir / "loops"
    loops_dir.mkdir(parents=True)
    # 停用所有内置环避免干扰
    for bname in loops.BUILTIN_ORDER:
        (loops_dir / f"{bname}.md").write_text(f"---\nname: {bname}\nenabled: false\n---\n", encoding="utf-8")

    # 场景 A：一次性专注 Loop 成功跑完自动退役
    ok_loop = loops_dir / "probe_friday.md"
    ok_loop.write_text(
        "---\nname: probe_friday\nlabel: 核查周五早归\nschedule: once\n---\n\n查清周五早归。\n",
        encoding="utf-8",
    )
    # 场景 B：一次性 Loop 连续失败 3 次自动退役防死循环
    fail_loop = loops_dir / "flaky_once.md"
    fail_loop.write_text(
        "---\nname: flaky_once\nlabel: 易失败一次性\nschedule: once\n---\n\n测试失败退役。\n",
        encoding="utf-8",
    )

    cfg = Config(target="akashic:test", review_at="off")
    rt = runtime.Runtime(_FakeCtx(ws), cfg)  # type: ignore[arg-type]
    monkeypatch.setattr(rt, "_save", AsyncMock())
    monkeypatch.setattr(rt, "_turns", AsyncMock(return_value=[]))
    monkeypatch.setattr(rt, "_user_state", AsyncMock(return_value="正常"))

    async def fake_run_detail(_now: datetime, kind: str, *_args: Any, **_kwargs: Any) -> tuple[str, bool, str]:
        if kind == "loop-probe_friday":
            return "complete", False, "programmatic:watch-once-ok"
        return "error", False, "programmatic:watch-once-err"

    monkeypatch.setattr(rt, "_run_agent_detail", fake_run_detail)
    now = datetime(2026, 12, 19, 16, 30, tzinfo=CST)

    # 第 1 次链跑：probe_friday 成功退役；flaky_once 失败 1 次仍保持 enabled
    await rt._run_due_loops(now, [])
    assert "enabled: false" in ok_loop.read_text(encoding="utf-8")
    assert "enabled: false" not in fail_loop.read_text(encoding="utf-8")
    assert rt.state.loop_tries["flaky_once"] == 1

    # 第 2 次失败：仍不退役
    await rt._run_due_loops(now + timedelta(minutes=5), [])
    assert "enabled: false" not in fail_loop.read_text(encoding="utf-8")
    assert rt.state.loop_tries["flaky_once"] == 2

    # 第 3 次失败：满 3 次自动退役，不再死循环
    await rt._run_due_loops(now + timedelta(minutes=10), [])
    assert "enabled: false" in fail_loop.read_text(encoding="utf-8")
    assert rt.state.loop_tries["flaky_once"] == 0
    assert await rt._loops_due(now + timedelta(minutes=15)) is False


def test_questions_stats_replaces_false_negative_with_timeline_and_ledger_push_col(tmp_path: Path) -> None:
    watch_dir = tmp_path / "watch"
    tl_dir = watch_dir / "timeline"
    tl_dir.mkdir(parents=True)

    # 1) 全是「没动静」（埋点假阴性）时，停用「没动静」计数，改按 timeline 推后发声统计
    (watch_dir / "archive.md").write_text(
        "- 2026-12-18 [说] 叫醒主Agent 12-17 19:30「推送A」 → 没动静\n"
        "- 2026-12-18 [说] 叫醒主Agent 12-17 20:00「推送B」 → 没动静\n"
        "- 2027-01-01 [说] 叫醒主Agent 12-31 23:50「跨年推送C」 → 没动静\n",
        encoding="utf-8",
    )
    (tl_dir / "2026-12.md").write_text(
        "- [2026-12-17 周四 19:45] 他说：收到A\n"
        "- [2026-12-17 周四 21:30] 他说：晚点看到B\n",
        encoding="utf-8",
    )
    (tl_dir / "2027-01.md").write_text(
        "- [2027-01-01 周五 00:10] 他说：跨年收到C\n",
        encoding="utf-8",
    )
    out = questions.stats(watch_dir)
    assert "已停用「没动静」失真口径" in out
    assert "没动静 2" not in out
    assert "- 晚上：共 2 条，30m内发声 1 / 60m内 1 / 120m内 2" in out
    assert "- 深夜：共 1 条，30m内发声 1 / 60m内 1 / 120m内 1" in out

    # 2) 若客户端真的回报过「点开」等真实回执，则保留客户端回执统计
    (watch_dir / "archive.md").write_text(
        "- 2026-12-18 [说] 叫醒主Agent 12-17 19:30「推送A」 → 点开\n"
        "- 2026-12-18 [说] 叫醒主Agent 12-17 20:00「推送B」 → 没动静\n",
        encoding="utf-8",
    )
    out_real = questions.stats(watch_dir)
    assert "点开 1" in out_real

    # 3) render_ledger 包含 改动/动作 与 推送 列
    specs, _ = loops.load_loops(watch_dir, date(2026, 12, 19))
    runs: dict[str, list[dict[str, object]]] = {}
    t0 = datetime(2026, 12, 19, 5, 0, tzinfo=CST)
    loops.record_loop_run(
        runs, "explore", now=t0, status="complete", duration_s=10.0,
        changed_files=["watch/journal/2026-12-19.md"], pushed=True, session_id="s1",
    )
    ledger = loops.render_ledger(specs, runs, now=t0)
    assert "| 改动/动作 | 连续空转 | 推送 |" in ledger
    assert "| 1/1 | 1 | 0 | 1 |" in ledger


@pytest.mark.asyncio
async def test_p1_guards_retry_storm_busy_future_once_and_overwritten_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = tmp_path
    watch_dir = ws / "watch"
    loops_dir = watch_dir / "loops"
    loops_dir.mkdir(parents=True)
    for bname in loops.BUILTIN_ORDER:
        (loops_dir / f"{bname}.md").write_text(f"---\nname: {bname}\nenabled: false\n---\n", encoding="utf-8")

    # P1-1: 模型链失败时恢复默认轮询间隔，不陷入 5s 重试风暴
    (watch_dir / "WATCH.md").write_text(
        "# 值班嘱托\n\n## 叫醒我\n- [到 2026-12-25] [2026-12-19 23:54] 已到期但上次模型挂了\n\n## 留意\n",
        encoding="utf-8",
    )
    cfg = Config(target="akashic:test", interval_minutes=10, review_at="off")
    rt = runtime.Runtime(_FakeCtx(ws), cfg)  # type: ignore[arg-type]
    monkeypatch.setattr(rt, "_save", AsyncMock())
    monkeypatch.setattr(rt, "_turns", AsyncMock(return_value=[]))
    monkeypatch.setattr(rt, "_user_state", AsyncMock(return_value="正常"))

    now = datetime(2026, 12, 19, 23, 55, tzinfo=CST)
    rt.state.orders_checked = datetime(2026, 12, 19, 23, 45, tzinfo=CST).isoformat()
    rt._last_judge_failed = True
    assert await rt._next_sleep_seconds(now) == 600.0
    rt._last_judge_failed = False

    # P1-2: 后台忙且存在一个已到期 Loop 时，仍能准确计算 23:58 未来 once Loop 的唤醒间隔（不被遮挡）
    (watch_dir / "WATCH.md").write_text("# 值班嘱托\n\n## 叫醒我\n\n## 留意\n", encoding="utf-8")
    (loops_dir / "running_now.md").write_text(
        "---\nname: running_now\nschedule: once\n---\n\n正在跑的。\n", encoding="utf-8"
    )
    (loops_dir / "future_once.md").write_text(
        "---\nname: future_once\nschedule: \"once 2026-12-19 23:58\"\nexpires: 2026-12-19\n---\n\n23:58 跑。\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(rt, "_busy", lambda: True)
    sleep_s = await rt._next_sleep_seconds(now)
    assert 180.0 <= sleep_s <= 182.0  # 3 分钟 + 1s 缓冲，不会睡 600s 错过午夜

    # P1-3: once 执行期间同名文件被改写为新版预约，旧任务结束后不误停新版
    monkeypatch.setattr(rt, "_busy", lambda: False)
    target_path = loops_dir / "evolve_once.md"
    target_path.write_text(
        "---\nname: evolve_once\nschedule: once\n---\n\n旧版任务。\n", encoding="utf-8"
    )
    specs, warnings = loops.load_loops(watch_dir, now.date())
    ev_spec = next(s for s in specs if s.name == "evolve_once")

    async def fake_overwrite_during_run(*_args: Any, **_kwargs: Any) -> tuple[str, bool, str]:
        target_path.write_text(
            "---\nname: evolve_once\nschedule: \"once 2026-12-20 10:00\"\nenabled: true\n---\n\n新版预约。\n",
            encoding="utf-8",
        )
        return "complete", False, "programmatic:watch-overwrite"

    monkeypatch.setattr(rt, "_run_agent_detail", fake_overwrite_during_run)
    st = await rt._execute_loop(
        now, ev_spec, orders=[], specs=specs, warnings=warnings, manual=False, chain_day="2026-12-19"
    )
    assert st == "complete"
    assert "enabled: true" in target_path.read_text(encoding="utf-8")
    assert "enabled: false" not in target_path.read_text(encoding="utf-8")


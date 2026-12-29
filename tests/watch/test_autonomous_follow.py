from __future__ import annotations

import asyncio
from contextlib import nullcontext
from datetime import datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from plugins.watch import orders, questions, runtime, watcher
from plugins.watch.settings import Config


def make_runtime(tmp_path: Path) -> runtime.Runtime:
    ctx = MagicMock()
    ctx.runtime.workspace = tmp_path
    ctx.workspace_root.return_value = tmp_path / "watch"
    ctx.workspace_root.return_value.mkdir()
    ctx.data_root = tmp_path / "data"
    ctx.data_root.mkdir()
    ctx.runtime_scope.side_effect = nullcontext
    return runtime.Runtime(ctx, Config())


@pytest.mark.asyncio
async def test_follow_wakes_for_new_keys_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rt = make_runtime(tmp_path)
    started, judged = asyncio.Event(), asyncio.Event()

    async def full(_now: datetime) -> None:
        started.set()

    async def quick(_now: datetime) -> None:
        judged.set()

    tick = AsyncMock(side_effect=full)
    judge = AsyncMock(side_effect=quick)
    monkeypatch.setattr(rt, "tick", tick)
    monkeypatch.setattr(rt, "_judge_pending", judge)
    monkeypatch.setattr(rt, "_next_sleep_seconds", AsyncMock(return_value=300))
    task = asyncio.create_task(rt.follow())
    try:
        await asyncio.wait_for(started.wait(), 1)
        first = await rt.emit("sample", title="change", key="stable")
        await asyncio.wait_for(judged.wait(), 1)
        assert first == await rt.emit("sample", title="retry", key="stable")
        assert not rt._incoming.is_set()
        tick.assert_awaited_once()
        judge.assert_awaited_once()
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("decision", "status", "retained"),
    [
        ("log", "complete", True),
        ("inbox", "complete", True),
        ("wake", "failed", True),
        ("wake", "complete", False),
    ],
)
async def test_due_handoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, decision: watcher.Target, status: str, retained: bool
) -> None:
    rt = make_runtime(tmp_path)
    now = datetime.now(rt.zone).replace(second=0, microsecond=0)
    path = rt.root / "WATCH.md"
    path.write_text(f"## 叫醒我\n- [{now:%Y-%m-%d %H:%M}] 检查还有没有后续\n")
    due = orders.maintain(rt.root, now.date())
    agent = AsyncMock(return_value=status)
    monkeypatch.setattr(rt, "_run_agent", agent)
    monkeypatch.setattr(rt, "_context", AsyncMock(return_value=("", "")))
    monkeypatch.setattr(rt, "_user_state", AsyncMock(return_value=""))

    async def judge(*args: Any) -> watcher.Outcome:
        return watcher.Outcome([watcher.Verdict(args[4][0], decision, "why", None)], model="test")

    monkeypatch.setattr(runtime, "judge", judge)
    await rt._judge(now, due, due, [])
    assert bool(orders.parse(path.read_text())) == retained
    assert "检查还有没有后续" in (rt.root / "inbox.md").read_text()
    assert agent.await_count == int(decision == "wake")


def test_archived_drop_not_injected(tmp_path: Path) -> None:
    (tmp_path / "archive.md").write_text(
        "- 2026-01-01 [查] probe：无需持续观察 → 放下\n- 2026-01-01 [查] news：订阅 → 接成来源\n"
    )
    marks = questions.marks(tmp_path)
    assert "probe" not in marks and "news" in marks
    assert "probe" in (tmp_path / "archive.md").read_text()


@pytest.mark.asyncio
async def test_event_order_held_by_quota_is_not_archived(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rt = make_runtime(tmp_path)
    now = datetime.now(rt.zone)
    path = rt.root / "WATCH.md"
    path.write_text("## 叫醒我\n- 下一次变化请核实\n")
    active = orders.maintain(rt.root, now.date())
    rt.state.wakes = [now.isoformat()] * rt.config.daily_wakes
    monkeypatch.setattr(rt, "_context", AsyncMock(return_value=("", "")))
    agent = AsyncMock(return_value="complete")
    monkeypatch.setattr(rt, "_run_agent", agent)
    pending = await rt._append([("test", "changed", False)], now)
    outcome = watcher.Outcome([watcher.Verdict(pending[0], "wake", "matched", 1)], model="test")
    monkeypatch.setattr(runtime, "judge", AsyncMock(return_value=outcome))
    await rt._judge(now, active, [], pending)
    agent.assert_not_awaited()
    assert "下一次变化请核实" in path.read_text()
    assert "changed" in (rt.root / "inbox.md").read_text()

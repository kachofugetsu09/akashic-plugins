"""Replay synthetic Agy frames through the service and persistent watch manager."""

import asyncio
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from plugins.herdr.blocked import classify_visible_screen
from plugins.herdr.service import HerdrService
from plugins.herdr.watches import ChatCursor
from plugins.jobs.contract import JobWatch

BOX = "\n──────────\n>\n──────────\n"
STEPS = "⣾ 1/7 steps · Example 2m 7s\n  ⎿  ✓ First\n     ● Second\n     ..."
QUEUE = "▸ follow up… (alt+m to send immediately)"


def setup_watch(path: Path, agent: str = "agy") -> tuple[HerdrService, Mock, dict[str, Any], list[JobWatch]]:
    svc = HerdrService(path)
    jobs: list[JobWatch] = []
    notices = Mock()
    notices.watch.side_effect = jobs.append
    svc.watches.bind(notices)
    client = Mock(machine=svc.registry.get("local"), foreground_profile=AsyncMock(return_value={}))
    client.snapshot = AsyncMock(return_value={
        "workspaces": [{"workspace_id": "w"}],
        "tabs": [{"workspace_id": "w", "tab_id": "t"}],
        "panes": [{"tab_id": "t", "pane_id": "p", "agent": agent, "agent_status": "done", "terminal_id": "term"}],
        "agents": [{"pane_id": "p", "state_change_seq": 5}],
    })
    client.call = AsyncMock(return_value={"read": {"text": STEPS + "\n" + QUEUE + BOX}})
    svc._clients["local"] = client
    pane = dict(client.snapshot.return_value["panes"][0], machine_id="local", agent_status="working", state_change_seq=4)
    return svc, client, pane, jobs


@pytest.mark.parametrize("symbol", list("⣾⣽⣻⢿⡿⣟⣯⣷"))
def test_steps_beat_empty_prompt(symbol: str) -> None:
    frame = "\x1b[32m" + symbol + "\x1b[0m" + STEPS[1:] + BOX
    assert classify_visible_screen(frame) == "working"


@pytest.mark.asyncio
@pytest.mark.parametrize("frame", [STEPS, "⣟ Thinking…", QUEUE, STEPS + "\n" + QUEUE])
@pytest.mark.parametrize("status", ["done", "idle"])
async def test_activity_vetoes_settlement_even_with_zero_delay(tmp_path: Path, frame: str, status: str) -> None:
    svc, client, pane, jobs = setup_watch(tmp_path)
    client.snapshot.return_value["panes"][0]["agent_status"] = status
    client.call.return_value = {"read": {"text": frame + BOX}}
    w = svc.watches.start("s", pane, settle_seconds=0)
    await svc.refresh_machine("local")
    assert w and w.state == "watching" and w.pending_since_ms is None
    client.call.return_value = {"read": {"text": frame + "\nInterrupted by user" + BOX}}
    await svc.refresh_machine("local")
    result = await asyncio.wait_for(jobs[0].settled(), 1)
    assert result and result.detail == f"agy · {status}"


@pytest.mark.asyncio
async def test_false_done_resets_timer_before_freezing_results(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    svc, client, pane, jobs = setup_watch(tmp_path)
    now = 10000
    monkeypatch.setattr("plugins.herdr.service.now_ms", lambda: now)
    monkeypatch.setattr("plugins.herdr.watches.now_ms", lambda: now)
    cursor = AsyncMock(return_value=ChatCursor("log", 40, "stamp"))
    monkeypatch.setattr(svc, "chat_cursor", cursor)
    w = svc.watches.start("s", pane, cursor=ChatCursor("log", 5, "start"))
    other = svc.watches.start("peer", pane, following=True)
    active = client.call.return_value
    client.call.return_value = {"read": {"text": BOX}}
    await svc.refresh_machine("local")
    assert w and other and w.pending_since_ms == now
    now += 3000
    client.call.return_value = active
    for _ in range(4):
        await svc.refresh_machine("local")
        assert w.state == other.state == "watching"
        assert w.pending_since_ms is None and w.chat_end is None
        assert svc.watches.interval("local", 3) == 3
        now += 3000
    cursor.assert_not_awaited()
    assert client.call.await_count == 5  # one visible read per snapshot for both watchers
    client.call.return_value = {"read": {"text": STEPS + "\n" + QUEUE + "\nFinal answer" + BOX}}
    await svc.refresh_machine("local")
    assert w.pending_since_ms == now
    now += 3000
    await svc.refresh_machine("local")
    assert w.chat_end == 40 and w.chat_stamp == "stamp"
    for job in jobs:
        result = await asyncio.wait_for(job.settled(), 1)
        assert result and result.detail == "agy · done"
    cursor.return_value = ChatCursor("log", 80, "later")
    await svc.refresh_machine("local")
    assert client.call.await_count == 7 and cursor.await_count == 1 and w.chat_end == 40


@pytest.mark.asyncio
async def test_approval_exit_and_done_file_keep_their_meaning(tmp_path: Path) -> None:
    svc, client, pane, jobs = setup_watch(tmp_path)
    w = svc.watches.start("s", pane, settle_seconds=0, done_file="flag", mtime=10)
    client.file_mtime = AsyncMock(return_value=10)
    client.call.return_value = {"read": {"text": BOX}}
    await svc.refresh_machine("local")
    assert w and w.waiting_for_done_file
    client.file_mtime.return_value = 11
    client.call.return_value = {"read": {"text": STEPS + BOX}}
    await svc.refresh_machine("local")
    assert w.state == "watching"
    client.call.return_value = {"read": {"text": BOX}}
    await svc.refresh_machine("local")
    assert w.state == "settled" and w.outcome_detail == "agy · done"
    svc.watches.start("s", pane)
    question = "Question 1/1: Proceed?\n> 1. Yes\n  2. No\n↑/↓ Navigate · enter Select"
    client.call.return_value = {"read": {"text": STEPS + BOX + question}}
    await svc.refresh_machine("local")
    answer = await asyncio.wait_for(jobs[-1].settled(), 1)
    assert answer and answer.detail.startswith("waiting_for_input: Question")
    svc.watches.start("s", pane)
    client.snapshot.return_value["panes"][0]["exited"] = True
    client.call.reset_mock()
    await svc.refresh_machine("local")
    failed = await asyncio.wait_for(jobs[-1].settled(), 1)
    assert failed and failed.status == "failed" and failed.detail == "pane exited"
    client.call.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("agent", ["claude", "codex"])
async def test_other_harnesses_ignore_agy_frames(tmp_path: Path, agent: str) -> None:
    svc, _, pane, _ = setup_watch(tmp_path, agent)
    w = svc.watches.start("s", pane, settle_seconds=0)
    await svc.refresh_machine("local")
    assert w and w.state == "settled" and w.outcome_detail == f"{agent} · done"


@pytest.mark.asyncio
async def test_no_extra_reconcile_while_spinner_is_visible(tmp_path: Path) -> None:
    svc, client, pane, _ = setup_watch(tmp_path)
    subscribed = asyncio.Event()
    stop = asyncio.Event()

    async def subscribe(*_: Any) -> None:
        subscribed.set()
        await stop.wait()

    client.subscribe = subscribe
    w = svc.watches.start("s", pane, settle_seconds=0.02)
    task = asyncio.create_task(svc._watch_machine("local", stop))
    try:
        await asyncio.wait_for(subscribed.wait(), 1)
        await asyncio.sleep(0.15)
        print("snapshots", client.snapshot.await_count, "reads", client.call.await_count, "state", w and w.state)
        assert client.snapshot.await_count == client.call.await_count == 1
        assert w and w.state == "watching"
    finally:
        stop.set()
        await task


@pytest.mark.parametrize("frame", [
    "> previous request\n⣷ Generating…",
    "▸ pending\n(alt+m to send immediately)" + BOX,
    QUEUE + BOX + "Press up to edit queued messages",
    STEPS + BOX + "\n" * 30,
])
def test_cropped_or_wrapped_progress(frame: str) -> None:
    assert classify_visible_screen(frame) == "working"


@pytest.mark.parametrize("history", [
    STEPS + "\nFinished",
    QUEUE + "\nInterrupted",
    STEPS + BOX + "Next turn finished",
    "Example: " + QUEUE,
    "✓ 7/7 steps · Complete",
])
def test_history_is_not_activity(history: str) -> None:
    assert classify_visible_screen(history + BOX) == "idle"

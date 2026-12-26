from __future__ import annotations

import asyncio
import base64
import json
import os
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from plugins.herdr.blocked import detect_missed_blocker, is_startup_waiting_screen
from plugins.herdr.client import LocalHerdrClient
from plugins.herdr.protocol import (
    MachineConfig,
    is_pane_topology_event,
    normalize_snapshot,
)
from plugins.herdr.remote_bridge import REMOTE_BRIDGE_SCRIPT, RemoteHerdrClient
from plugins.herdr.service import HerdrService
from plugins.herdr.watches import WatchManager
from plugins.jobs.contract import JobWatch


def raw(status: str = "idle", seq: Any = 3) -> dict[str, Any]:
    return {
        "workspaces": [{"workspace_id": "w"}],
        "tabs": [{"workspace_id": "w", "tab_id": "t"}],
        "panes": [
            {
                "tab_id": "t",
                "pane_id": "p",
                "agent": "codex",
                "terminal_id": "fallback",
                "agent_status": status,
                "title": "2 shells still running",
            }
        ],
        "agents": [{"pane_id": "p", "state_change_seq": seq, "terminal_id": "instance"}],
    }


def snapshot(status: str = "idle", seq: Any = 3) -> dict[str, Any]:
    return normalize_snapshot(MachineConfig("local", "local"), raw(status, seq))


def pane(snap: dict[str, Any]) -> dict[str, Any]:
    return snap["projects"][0]["sessions"][0]


def bind(svc: HerdrService) -> list[JobWatch]:
    jobs: list[JobWatch] = []
    notices = Mock()
    notices.watch.side_effect = jobs.append
    svc.watches.bind(notices)
    svc.watches.restore()
    svc.watches.bind(notices)
    return jobs


async def observe(manager: WatchManager, machine: str, snap: dict[str, Any]) -> None:
    client = LocalHerdrClient(MachineConfig(machine, machine))
    mtimes = {wid: await client.file_mtime(path) if path else None for wid, path in manager.targets(machine).items()}
    manager.on_snapshot(machine, snap, mtimes)


def test_protocol() -> None:
    for kind in ("pane.created", "pane.closed", "pane.exited", "pane.agent_detected", "workspace.closed", "tab.closed"):
        assert is_pane_topology_event(kind) and is_pane_topology_event(kind.replace(".", "_"))
    assert not is_pane_topology_event("pane.updated")
    for seq in (False, True, "5", None, 0, 4):
        p = pane(snapshot(seq=seq))
        assert p["state_change_seq"] is (seq if type(seq) is int else None)
        assert p["terminal_id"] == "instance"
    data = raw()
    data["agents"] = []
    p = pane(normalize_snapshot(MachineConfig("local", "local"), data))
    assert p["state_change_seq"] is None and p["terminal_id"] == "fallback"


@pytest.mark.asyncio
async def test_serial_refresh_and_ui_isolation(tmp_path: Path) -> None:
    svc = HerdrService(tmp_path)
    bind(svc)
    w = svc.watches.start("s", pane(snapshot()), settle_seconds=0)
    client = Mock(machine=svc.registry.get("local"), call=AsyncMock(return_value={"read": {"text": ""}}))
    svc._clients["local"] = client
    gate = asyncio.Event()
    calls = 0

    async def slow() -> dict[str, Any]:
        nonlocal calls
        calls += 1
        if calls == 1:
            await gate.wait()
            return raw()
        return raw("working", 4)

    client.snapshot = AsyncMock(side_effect=slow)
    tasks = [asyncio.create_task(svc.refresh_machine("local", broadcast=False)) for _ in range(20)]
    await asyncio.sleep(0)
    assert calls == 1
    gate.set()
    await asyncio.gather(*tasks)
    assert calls == 2 and w and w.seen_working
    svc._patch_snapshot_pane_status("local", "p", "done")
    assert w.state == "watching" and w.pending_since_ms is None
    assert pane(svc._snapshots["local"])["state_change_seq"] == 4
    client.snapshot = AsyncMock(return_value={})
    assert not (await svc.refresh_machine("local"))["online"]
    assert svc.watches.active("local") is w


@pytest.mark.asyncio
async def test_reconcile_wakes_and_rechecks_timer(tmp_path: Path) -> None:
    svc = HerdrService(tmp_path)
    jobs = bind(svc)
    client = Mock(machine=svc.registry.get("local"), call=AsyncMock(return_value={"read": {"text": ""}}))
    svc._clients["local"] = client
    client.snapshot = AsyncMock(side_effect=[raw(), raw("done", 4), raw("idle", 4)])
    ready = asyncio.Event()

    async def subscribe(callback: Any, stop: asyncio.Event) -> None:
        await asyncio.sleep(0)
        ready.set()
        await stop.wait()

    client.subscribe = subscribe
    stop = asyncio.Event()
    task = asyncio.create_task(svc._watch_machine("local", stop))
    try:
        await asyncio.wait_for(ready.wait(), 1)
        wake = svc._reconcile_wake["local"]
        assert not wake.is_set()
        svc.watches.start("s", pane(snapshot()), settle_seconds=0.04)
        assert wake.is_set() and svc._has_active_work("local")
        await svc.refresh_machine("local")
        outcome = await asyncio.wait_for(jobs[0].settled(), 1)
        assert outcome and outcome.status == "completed" and client.snapshot.await_count == 3
    finally:
        stop.set()
        await task


@pytest.mark.asyncio
async def test_done_file_and_flicker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    svc = HerdrService(tmp_path)
    jobs = bind(svc)
    manager = svc.watches
    flag = tmp_path / "flag"
    flag.touch()
    os.utime(flag, (100, 100))
    now = 5000
    monkeypatch.setattr("plugins.herdr.watches.now_ms", lambda: now)
    w = manager.start("s", pane(snapshot()), done_file=str(flag), mtime=100000)
    await observe(manager, "local", snapshot("done", 5))
    assert w and w.waiting_for_done_file and w.pending_since_ms is None
    flag.unlink()
    await observe(manager, "local", snapshot("idle", 5))
    assert w.waiting_for_done_file
    flag.touch()
    await observe(manager, "local", snapshot("done", 5))
    now += 2000
    await observe(manager, "local", snapshot("working", 6))
    assert w.pending_since_ms is None
    now += 5000
    await observe(manager, "local", snapshot("idle", 7))
    assert w.state == "watching"
    now += 3001
    await observe(manager, "local", snapshot("idle", 7))
    result = await jobs[0].settled()
    assert result and result.status == "completed"
    flag.unlink()
    manager.start("s", pane(snapshot()), done_file=str(flag))
    await observe(manager, "local", snapshot("done", 7))
    assert manager.active("local")
    await observe(manager, "local", snapshot("exited", 7))
    failure = await jobs[1].settled()
    assert failure and failure.status == "failed" and "done_file" in failure.detail


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["exited", "disappeared", "instance replaced", "regressed", "idle"])
async def test_restore_and_ack(tmp_path: Path, reason: str) -> None:
    svc = HerdrService(tmp_path)
    bind(svc)
    svc.watches.start("s", pane(snapshot()), settle_seconds=0)
    svc = HerdrService(tmp_path)
    jobs = bind(svc)
    assert len(jobs) == 1
    await observe(svc.watches, "local", {"online": False})
    assert svc.watches.active("local")
    snap = snapshot(seq=2 if reason == "regressed" else 4)
    if reason == "exited":
        pane(snap)["exited"] = True
    elif reason == "disappeared":
        snap["projects"] = []
    elif reason == "instance replaced":
        pane(snap)["terminal_id"] = "new"
    await observe(svc.watches, "local", snap)
    await observe(svc.watches, "local", snapshot("working"))
    outcome = await jobs[0].settled()
    assert outcome and reason in outcome.detail
    assert outcome.status == ("completed" if reason == "idle" else "failed")
    again = HerdrService(tmp_path)
    (job,) = bind(again)
    assert await job.settled() == outcome
    assert job.acknowledged
    await job.acknowledged()
    assert not bind(HerdrService(tmp_path))
    assert json.loads((tmp_path / "watches.json").read_text())[0]["state"] == "delivered"


@pytest.mark.asyncio
async def test_supersede_stop_and_blocked(tmp_path: Path) -> None:
    svc = HerdrService(tmp_path)
    jobs = bind(svc)
    m = svc.watches
    for _ in range(2):
        m.start("s", pane(snapshot(seq=None)), settle_seconds=0)
    await observe(m, "local", snapshot(seq=None))
    assert await jobs[0].settled() is None and m.active("local")
    assert jobs[1].stop and await jobs[1].stop() and not await jobs[1].stop()
    assert await jobs[1].settled() is None and not svc._clients
    m.start("s", pane(snapshot()))
    for _ in range(2):
        await observe(m, "local", snapshot("blocked"))
    outcome = await jobs[-1].settled()
    assert outcome and outcome.status == "completed" and outcome.detail.startswith("waiting_for_input:")
    assert len(jobs) == 3 and not m.active("local")


@pytest.mark.asyncio
async def test_downgrade_recovery_and_bridge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "test.sock"
    path.touch()
    client = LocalHerdrClient(MachineConfig("local", "local", socket_path=str(path)))
    monkeypatch.setattr(client, "snapshot", AsyncMock(return_value=raw()))
    streams = iter(
        [
            b'{"error":{"code":"pane_not_found"}}\n',
            b'{}\n{"event":"pane_created"}\n',
            b'{}\n{"event":"pane_agent_status_changed"}\n',
        ]
    )
    writers: list[Mock] = []

    async def connect(*args: Any, **kwargs: Any) -> tuple[asyncio.StreamReader, Mock]:
        reader = asyncio.StreamReader()
        reader.feed_data(next(streams))
        writer = Mock(spec=asyncio.StreamWriter)
        writers.append(writer)
        return reader, writer

    monkeypatch.setattr(asyncio, "open_unix_connection", connect)
    stop = asyncio.Event()

    async def callback(ev: dict[str, Any]) -> None:
        if ev["event"] == "pane_agent_status_changed":
            stop.set()

    await asyncio.wait_for(client.subscribe(callback, stop), 1)
    assert [b"pane_id" in writer.write.call_args.args[0] for writer in writers] == [True, False, True]
    remote = RemoteHerdrClient(client.machine, local_on_host=True)
    cfg = json.loads(base64.b64decode(remote._build_argv()[-1]))
    assert {"pane.created", "pane_created"} <= set(cfg["pane_topology_events"])
    compile(REMOTE_BRIDGE_SCRIPT, "bridge", "exec")
    cb = AsyncMock()
    remote._callbacks.add(cb)
    remote._handle_line(b'{"kind":"sub_error","message":"oops"}')
    assert remote.last_sub_error == "oops"
    remote._handle_line(b'{"kind":"ready"}')
    await asyncio.sleep(0)
    cb.assert_awaited_once_with({"event": "ready"})


@pytest.mark.asyncio
async def test_old_snapshot_cannot_fail_new_watch(tmp_path: Path) -> None:
    svc = HerdrService(tmp_path)
    jobs = bind(svc)
    client = Mock(machine=svc.registry.get("local"), call=AsyncMock(return_value={"read": {"text": ""}}))
    svc._clients["local"] = client
    gate = asyncio.Event()

    async def stale() -> dict[str, Any]:
        await gate.wait()
        return raw("idle", 1)

    client.snapshot = stale
    task = asyncio.create_task(svc.refresh_machine("local"))
    await asyncio.sleep(0)
    w = svc.watches.start("s", pane(snapshot()), settle_seconds=0)
    gate.set()
    await task
    assert w and w.state == "watching"
    client.snapshot = AsyncMock(return_value=raw("idle", 5))
    await svc.refresh_machine("local", broadcast=False)
    outcome = await jobs[0].settled()
    assert outcome and outcome.status == "completed"


@pytest.mark.asyncio
async def test_rebind_preserves_one_watch_and_bounds_history(tmp_path: Path) -> None:
    svc = HerdrService(tmp_path)
    old = bind(svc)
    manager = svc.watches
    manager.start("s", pane(snapshot("blocked")), answering=True)
    manager.bind(None)
    assert await old[0].settled() is None
    jobs = bind(svc)
    await observe(manager, "local", snapshot("blocked"))
    assert manager.active("local")
    await observe(manager, "local", snapshot("blocked", 5))
    assert len(jobs) == 1 and await jobs[0].settled()
    for _ in range(55):
        manager.start("s", pane(snapshot()))
    states = [w["state"] for w in json.loads(manager.path.read_text())]
    assert states.count("cancelled") == 50 and states.count("settled") == states.count("watching") == 1


CODEX_TRUST_WRAPPED = """
  Folder access
  /home/huashen/coding/huayue-bench

  Trust this folder? Codex can read, edit, and run
  files here, subject to your permission settings.
  Folder settings can run code automatically, even
  without a model request. Continue only if you
  trust these files. Your trust decision will be
  saved.

› 1. Trust and continue
  2. Back to Agent Command Center

  enter continue · esc back · ^c quit
"""

CODEX_STARTUP_WAIT = """
  >_ OpenAI Codex (v0.177.3)
     /home/huashen/coding/huayue-bench

› Reply with OK only

  Waiting for startup  · esc cancel
"""

CODEX_IDLE_COMPOSER = """
  Here is a summary:
  1. First item
  2. Second item

› Ask Codex to do anything

  ? for shortcuts
"""


def test_detect_missed_blocker_and_startup_wait() -> None:
    prompt = detect_missed_blocker(CODEX_TRUST_WRAPPED, allow_generic=False)
    assert prompt is not None
    assert "Trust this folder?" in prompt["question"]
    assert prompt["options"][0]["label"] == "Trust and continue"
    assert prompt["fingerprint"]

    legacy_agy = """
  Do you trust the contents of this project?
  › 1. Yes, I trust this folder
    2. No, exit
  ↑/↓ Navigate · enter Confirm
"""
    assert detect_missed_blocker(legacy_agy, allow_generic=False) is not None
    assert not is_startup_waiting_screen(CODEX_TRUST_WRAPPED)
    assert is_startup_waiting_screen(CODEX_STARTUP_WAIT)
    assert detect_missed_blocker(CODEX_STARTUP_WAIT, allow_generic=True) is None
    assert detect_missed_blocker(CODEX_IDLE_COMPOSER, allow_generic=True) is None
    assert detect_missed_blocker(CODEX_IDLE_COMPOSER, allow_generic=False) is None

    # Generic unknown startup dialog is caught before work starts, ignored after work starts.
    unknown_dialog = """
  Enable experimental mode?
  › 1. Yes
    2. No
  enter continue · esc cancel
"""
    assert detect_missed_blocker(unknown_dialog, allow_generic=True) is not None
    assert detect_missed_blocker(unknown_dialog, allow_generic=False) is None


@pytest.mark.asyncio
async def test_refresh_wakes_on_wrapped_trust_dialog_and_waits_on_startup(tmp_path: Path) -> None:
    svc = HerdrService(tmp_path)
    jobs = bind(svc)
    client = Mock(machine=svc.registry.get("local"))
    svc._clients["local"] = client

    # 1. Herdr still reports idle/seq=3 while Codex renders wrapped Folder access prompt.
    w = svc.watches.start("s", pane(snapshot("idle", 3)), settle_seconds=0)
    assert w is not None
    client.snapshot = AsyncMock(return_value=raw("idle", 3))
    client.call = AsyncMock(return_value={"read": {"text": CODEX_TRUST_WRAPPED}})
    await svc.refresh_machine("local")
    outcome = await asyncio.wait_for(jobs[0].settled(), 1)
    assert outcome and outcome.status == "completed"
    assert outcome.detail.startswith("waiting_for_input:")
    assert "Trust this folder?" in outcome.detail
    assert pane(svc._snapshots["local"])["agent_status"] == "blocked"

    # 2. After answering, Waiting for startup prevents false early completion on idle baseline_status="blocked".
    w2 = svc.watches.start("s", pane(svc._snapshots["local"]), settle_seconds=0, answering=True)
    assert w2 is not None and w2.answering
    client.call = AsyncMock(return_value={"read": {"text": CODEX_STARTUP_WAIT}})
    await svc.refresh_machine("local")
    assert w2.state == "watching" and w2.pending_since_ms is None

    # 3. Once working, refresh does not call pane.read.
    client.call.reset_mock()
    client.snapshot = AsyncMock(return_value=raw("working", 4))
    await svc.refresh_machine("local")
    assert w2.seen_working and w2.seen_seq_advance
    client.call.assert_not_awaited()

    # 4. Normal completion still wakes once done.
    client.snapshot = AsyncMock(return_value=raw("done", 5))
    client.call = AsyncMock(return_value={"read": {"text": CODEX_IDLE_COMPOSER}})
    await svc.refresh_machine("local")
    outcome2 = await asyncio.wait_for(jobs[1].settled(), 1)
    assert outcome2 and outcome2.status == "completed" and "waiting_for_input" not in outcome2.detail


@pytest.mark.asyncio
async def test_agy_question_beats_done_and_title_alone_is_not_enough(tmp_path: Path) -> None:
    svc = HerdrService(tmp_path)
    jobs = bind(svc)
    current = raw("done", 6)
    current["panes"][0].update(agent="agy", terminal_title="⚑ 1 needs you · Antigravity CLI")
    question = "Question 1/1: Choose a color?\n> 1. Red\n  2. Blue\n↑/↓ Navigate · enter Select · esc Skip"
    client = Mock(machine=svc.registry.get("local"))
    client.snapshot = AsyncMock(return_value=current)
    client.foreground_profile = AsyncMock(return_value={})
    client.call = AsyncMock(return_value={"read": {"text": question}})
    svc._clients["local"] = client
    # 1. 不需要预先监听。用户打开对话时也要能看到待答问题。
    assert pane(await svc.refresh_machine("local"))["agent_status"] == "blocked"
    client.call.return_value = {"read": {"text": "Done.\n──────\n>\n──────\n? for shortcuts"}}
    assert pane(await svc.refresh_machine("local"))["agent_status"] == "done"
    current["panes"][0]["terminal_title"] = "A regular chat"
    client.call.reset_mock()
    await svc.refresh_machine("local")
    client.call.assert_not_awaited()

    # 2. 即使标题缺失，已经在等本轮工作的会话也应收到需要输入的通知。
    assert svc.watches.start("s", {**pane(snapshot("working", 5)), "agent": "agy"}, settle_seconds=0)
    client.call.return_value = {"read": {"text": question}}
    assert pane(await svc.refresh_machine("local"))["agent_status"] == "blocked"
    result = await asyncio.wait_for(jobs[0].settled(), 1)
    assert result and result.detail.startswith("waiting_for_input: Question 1/1: Choose a color?")


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["blocked", "done"])
async def test_next_question_without_an_agent_transition(tmp_path: Path, status: str) -> None:
    svc = HerdrService(tmp_path)
    jobs = bind(svc)
    current = raw(status, 30)
    current["panes"][0].update(agent="agy", terminal_title="⚑ 1 needs you")
    first = "Question 1/2: Which season?\n> 1. [ ] Spring\n  2. [ ] Winter\n↑/↓ Navigate · enter Select"
    second = "Question 2/2: Which time?\n> 1. Day\n  2. Night\n↑/↓ Navigate · enter Submit All"
    client = Mock(machine=svc.registry.get("local"), snapshot=AsyncMock(return_value=current))
    client.foreground_profile = AsyncMock(return_value={})
    client.call = AsyncMock(return_value={"read": {"text": first}})
    svc._clients["local"] = client
    w = svc.watches.start("s", pane(await svc.refresh_machine("local")), answering=True)
    assert w
    client.call.return_value = {"read": {"text": first.replace("[ ] Spring", "[x] Spring")}}
    await svc.refresh_machine("local")
    assert w.state == "watching"
    client.call.return_value = {"read": {"text": second}}
    await svc.refresh_machine("local")
    result = await asyncio.wait_for(jobs[0].settled(), 1)
    assert result and "waiting_for_input: Question 2/2: Which time?" in result.detail


@pytest.mark.asyncio
async def test_write_in_seq_change_is_still_the_same_agy_question(tmp_path: Path) -> None:
    svc = HerdrService(tmp_path)
    jobs = bind(svc)
    current = raw("blocked", 57)
    current["panes"][0].update(agent="agy", terminal_title="⚑ 1 needs you")
    options = "Question 1/1: Which fruit?\n  1. Pear\n  2. Banana\n> 3. Write-in...\n"
    client = Mock(machine=svc.registry.get("local"), snapshot=AsyncMock(return_value=current))
    client.foreground_profile = AsyncMock(return_value={})
    client.call = AsyncMock(return_value={"read": {"text": options + "↑/↓ Navigate · enter Write-in · esc Skip"}})
    svc._clients["local"] = client
    w = svc.watches.start("s", pane(await svc.refresh_machine("local")), answering=True, settle_seconds=0)
    assert w
    current["panes"][0]["agent_status"] = "done"
    current["agents"][0]["state_change_seq"] = 58
    client.call.return_value = {"read": {"text": options + "\n  Your answer:\n  Mango\n\n  enter Submit · esc Back"}}
    assert pane(await svc.refresh_machine("local"))["agent_status"] == "blocked"
    assert w.state == "watching"
    client.call.return_value = {"read": {"text": "Mango\n──────\n>\n──────\n? for shortcuts"}}
    _ = await svc.refresh_machine("local")
    result = await asyncio.wait_for(jobs[0].settled(), 1)
    assert result and result.detail == "agy · done"

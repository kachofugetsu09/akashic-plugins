from __future__ import annotations

import asyncio
import base64
import json
import os
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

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
    client = Mock(machine=svc.registry.get("local"))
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
    client = Mock(machine=svc.registry.get("local"))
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
    client = Mock(machine=svc.registry.get("local"))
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

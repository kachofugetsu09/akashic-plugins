from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from plugins.herdr.client import LocalHerdrClient
from plugins.herdr.protocol import (
    EVENT_KINDS,
    PANE_EVENT_KINDS,
    MachineConfig,
    build_event_subscriptions,
    extract_snapshot_pane_ids,
)
from plugins.herdr.service import HerdrService


def test_extract_snapshot_pane_ids_and_build_subscriptions() -> None:
    raw = {
        "agents": [{"pane_id": "w8:p7Z"}, {"pane_id": "w1:p1"}],
        "workspaces": [
            {
                "id": "w8",
                "tabs": [{"panes": [{"pane_id": "w8:p7Z"}, {"pane_id": "w8:p8"}]}],
            }
        ],
    }
    pane_ids = extract_snapshot_pane_ids(raw)
    assert pane_ids == ["w8:p7Z", "w1:p1", "w8:p8"]

    subs = build_event_subscriptions(pane_ids)
    assert subs[: len(EVENT_KINDS)] == [{"type": k} for k in EVENT_KINDS]
    pane_subs = subs[len(EVENT_KINDS) :]
    assert pane_subs == [
        {"type": k, "pane_id": pid}
        for pid in pane_ids
        for k in PANE_EVENT_KINDS
    ]


@pytest.mark.asyncio
async def test_client_subscribe_includes_pane_status_and_resubscribes_on_topology_event(tmp_path: Path) -> None:
    sock_path = tmp_path / "herdr.sock"
    subscribe_calls: list[list[dict[str, str]]] = []
    snapshot_calls = 0

    async def handle_conn(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal snapshot_calls
        try:
            while True:
                line = await reader.readline()
                if not line:
                    break
                req = json.loads(line.decode("utf-8"))
                method = req.get("method")
                if method == "session.snapshot":
                    snapshot_calls += 1
                    panes = ["w1:p1"] if snapshot_calls == 1 else ["w1:p1", "w2:p2"]
                    resp = {
                        "id": req["id"],
                        "result": {"snapshot": {"agents": [{"pane_id": pid} for pid in panes], "workspaces": []}},
                    }
                    writer.write((json.dumps(resp) + "\n").encode("utf-8"))
                    await writer.drain()
                elif method == "events.subscribe":
                    subs = req["params"]["subscriptions"]
                    subscribe_calls.append(subs)
                    writer.write((json.dumps({"id": req["id"], "result": {"type": "subscription_started"}}) + "\n").encode("utf-8"))
                    await writer.drain()
                    if len(subscribe_calls) == 1:
                        writer.write((json.dumps({"event": "pane.created", "pane_id": "w2:p2"}) + "\n").encode("utf-8"))
                        await writer.drain()
                    else:
                        writer.write((json.dumps({"event": "pane.agent_status_changed", "pane_id": "w2:p2"}) + "\n").encode("utf-8"))
                        await writer.drain()
                        await asyncio.sleep(0.2)
                    break
        finally:
            writer.close()
            await writer.wait_closed()

    server = await asyncio.start_unix_server(handle_conn, path=str(sock_path))
    try:
        cfg = MachineConfig(id="local", label="local", transport="local", socket_path=str(sock_path))
        client = LocalHerdrClient(cfg)
        events: list[dict[str, Any]] = []
        stop = asyncio.Event()

        async def on_event(ev: dict[str, Any]) -> None:
            events.append(ev)
            if ev.get("event") == "pane.agent_status_changed":
                stop.set()

        await asyncio.wait_for(client.subscribe(on_event, stop), timeout=3.0)
    finally:
        server.close()
        await server.wait_closed()

    assert len(subscribe_calls) == 2
    assert {"type": "pane.agent_status_changed", "pane_id": "w1:p1"} in subscribe_calls[0]
    assert {"type": "pane.agent_status_changed", "pane_id": "w2:p2"} in subscribe_calls[1]
    assert [e["event"] for e in events] == ["pane.created", "pane.agent_status_changed"]


@pytest.mark.asyncio
async def test_client_subscribe_falls_back_on_stale_pane_not_found(tmp_path: Path) -> None:
    sock_path = tmp_path / "herdr-fallback.sock"
    subscribe_calls: list[list[dict[str, str]]] = []

    async def handle_conn(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while True:
                line = await reader.readline()
                if not line:
                    break
                req = json.loads(line.decode("utf-8"))
                method = req.get("method")
                if method == "session.snapshot":
                    resp = {"id": req["id"], "result": {"snapshot": {"agents": [{"pane_id": "stale:p1"}], "workspaces": []}}}
                    writer.write((json.dumps(resp) + "\n").encode("utf-8"))
                    await writer.drain()
                elif method == "events.subscribe":
                    subs = req["params"]["subscriptions"]
                    subscribe_calls.append(subs)
                    if any("pane_id" in s for s in subs):
                        err = {"id": "", "error": {"code": "pane_not_found", "message": "pane stale:p1 not found"}}
                        writer.write((json.dumps(err) + "\n").encode("utf-8"))
                        await writer.drain()
                        break
                    writer.write((json.dumps({"id": req["id"], "result": {"type": "subscription_started"}}) + "\n").encode("utf-8"))
                    await writer.drain()
                    writer.write((json.dumps({"event": "pane.updated", "pane_id": "w1:p1"}) + "\n").encode("utf-8"))
                    await writer.drain()
                    await asyncio.sleep(0.2)
                    break
        finally:
            writer.close()
            await writer.wait_closed()

    server = await asyncio.start_unix_server(handle_conn, path=str(sock_path))
    try:
        cfg = MachineConfig(id="local", label="local", transport="local", socket_path=str(sock_path))
        client = LocalHerdrClient(cfg)
        events: list[dict[str, Any]] = []
        stop = asyncio.Event()

        async def on_event(ev: dict[str, Any]) -> None:
            events.append(ev)
            stop.set()

        await asyncio.wait_for(client.subscribe(on_event, stop), timeout=3.0)
    finally:
        server.close()
        await server.wait_closed()

    assert len(subscribe_calls) == 2
    assert any("pane_id" in s for s in subscribe_calls[0])
    assert all("pane_id" not in s for s in subscribe_calls[1])
    assert [e["event"] for e in events] == ["pane.updated"]


@pytest.mark.asyncio
async def test_client_subscribe_ignores_herdr_replay_without_loop(tmp_path: Path) -> None:
    sock_path = tmp_path / "herdr-replay.sock"
    subscribe_calls: list[list[dict[str, str]]] = []
    panes = ["w1:p1"]

    async def handle_conn(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while True:
                line = await reader.readline()
                if not line:
                    break
                req = json.loads(line.decode("utf-8"))
                method = req.get("method")
                if method == "session.snapshot":
                    resp = {
                        "id": req["id"],
                        "result": {"snapshot": {"panes": [{"pane_id": pid} for pid in panes], "agents": [], "workspaces": []}},
                    }
                    writer.write((json.dumps(resp) + "\n").encode("utf-8"))
                    await writer.drain()
                elif method == "events.subscribe":
                    subs = req["params"]["subscriptions"]
                    subscribe_calls.append(subs)
                    writer.write((json.dumps({"id": req["id"], "result": {"type": "subscription_started"}}) + "\n").encode("utf-8"))
                    await writer.drain()
                    replay = [
                        {"event": "pane_created", "data": {"pane": {"pane_id": "w1:p1"}}},
                        {"event": "pane_created", "data": {"pane": {"pane_id": "w0:gone"}}},
                        {"event": "pane_agent_detected", "data": {"pane_id": "w1:p1"}},
                        {"event": "pane.agent_status_changed", "data": {"pane_id": "w1:p1", "agent_status": "working"}},
                    ]
                    if len(subscribe_calls) == 1:
                        replay.append({"event": "pane_created", "data": {"pane": {"pane_id": "w2:p2"}}})
                        panes[:] = ["w1:p1", "w2:p2"]
                    else:
                        replay.append({"event": "pane_created", "data": {"pane": {"pane_id": "w2:p2"}}})
                        replay.append({"event": "pane.agent_status_changed", "data": {"pane_id": "w2:p2", "agent_status": "idle"}})
                    for ev in replay:
                        writer.write((json.dumps(ev) + "\n").encode("utf-8"))
                        await writer.drain()
                    await asyncio.sleep(0.2)
                    break
        finally:
            writer.close()
            await writer.wait_closed()

    server = await asyncio.start_unix_server(handle_conn, path=str(sock_path))
    try:
        cfg = MachineConfig(id="local", label="local", transport="local", socket_path=str(sock_path))
        client = LocalHerdrClient(cfg)
        events: list[dict[str, Any]] = []
        stop = asyncio.Event()

        async def on_event(ev: dict[str, Any]) -> None:
            events.append(ev)
            if ev.get("event") == "pane.agent_status_changed" and (ev.get("data") or {}).get("pane_id") == "w2:p2":
                stop.set()

        await asyncio.wait_for(client.subscribe(on_event, stop), timeout=3.0)
    finally:
        server.close()
        await server.wait_closed()

    assert len(subscribe_calls) == 2
    assert {"type": "pane.agent_status_changed", "pane_id": "w2:p2"} in subscribe_calls[1]


def test_service_has_active_work() -> None:
    svc = HerdrService.__new__(HerdrService)
    svc._snapshots = {
        "local": {
            "online": True,
            "projects": [{"sessions": [{"pane_id": "w1:p1", "agent_status": "idle"}]}],
        }
    }
    assert svc._has_active_work("local") is False
    svc._snapshots["local"]["projects"][0]["sessions"][0]["agent_status"] = "working"
    assert svc._has_active_work("local") is True
    svc._snapshots["local"]["projects"][0]["sessions"][0]["agent_status"] = "blocked"
    assert svc._has_active_work("local") is True

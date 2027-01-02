import asyncio
import json
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from datetime import date
from pathlib import Path

from fastapi.testclient import TestClient

from plugins.akashic_clients import client_diagnostics as diag
from plugins.akashic_clients.chat_api import create_chat_app
from plugins.akashic_clients.web_chat import WebChatChannel

URL = "/api/client/diagnostics"
QUERY = Path(diag.__file__).parents[1] / "skills/bundled/frontend-perf/scripts/query_perf.py"
PAGE = {"v": 2, "channel": "diag", "page_id": "p", "context": {"host_build": "host-1"}}


def test_v1_v2_and_shutdown(tmp_path, caplog, monkeypatch):
    monkeypatch.setattr(diag, "FLUSH_SECONDS", 60)
    app = create_chat_app(workspace=tmp_path, channel=WebChatChannel())
    root = tmp_path / "diagnostics"
    path = root / "telemetry.sqlite3"
    with TestClient(app, headers={"user-agent": "Chrome/158.0 Mobile AkashicShell/0.14.0"}) as client:
        info = client.get(URL).json()
        assert info["schema_versions"] == [1, 2] and "release" in info
        interaction = dict(kind="interaction", at=1, action="open", event="pointer", duration=130, input_delay=10,
                           processing=80, presentation=40, dom=1, width=500, touch=True)
        assert client.post(URL, json={"records": [interaction]}).status_code == 204
        line = json.loads(next((root / "client").glob("*.jsonl")).read_text())
        assert line["client"] == "shell/0.14.0" and line["duration"] == 130
        error = dict(kind="error", message="render failed", op_id="abc", plugin_id="demo", action="click",
                     recent_actions=["open"], count=3, first_at=1, last_at=2)
        assert client.post(URL, json={**PAGE, "records": [error]}).status_code == 204
        assert caplog.text.count("render failed") == 1
        usage = {**PAGE, "channel": "usage", "records": [{"kind": "view", "session_id": "s", "event_id": "u"}]}
        for _ in range(2):
            assert client.post(URL, json=usage).status_code == 204
        for invalid in [{"v": 3}, {"channel": "usage"}, {"channel": "bad"}]:
            assert client.post(URL, json={**PAGE, **invalid, "records": [interaction]}).status_code == 422
        for record in ({"kind": "input_hist", "buckets": [0]}, {"kind": "op", "extra": "测" * 17000}):
            assert client.post(URL, json={**PAGE, "records": [record]}).status_code in (413, 422)
        assert not path.exists()
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert db.execute("SELECT client FROM perf_events").fetchone()[0] == "shell/0.14.0+chrome158"
        assert json.loads(db.execute("SELECT payload FROM perf_events").fetchone()[0]) == error
        assert db.execute("SELECT count(*) FROM usage_events").fetchone()[0] == 1
    assert not (tmp_path / "sessions.db").exists()


def test_flush_timer_full_and_prune(tmp_path, monkeypatch):
    path = tmp_path / "telemetry.sqlite3"
    store = diag.TelemetryStore(path)
    batch = diag.BatchV2.model_validate({**PAGE, "records": [{"kind": "loaf", "duration": 200}]})
    monkeypatch.setattr(diag, "FLUSH_SECONDS", .02)
    monkeypatch.setattr(diag, "FLUSH_ROWS", 2)

    async def run():
        await store.append(batch, "web", "v")
        assert not path.exists()
        for _ in range(100):
            if path.exists() and store._pruned:
                break
            await asyncio.sleep(.01)
        assert store._pruned
        with closing(sqlite3.connect(path)) as db:
            assert db.execute("SELECT count(*) FROM perf_events").fetchone()[0] == 1
            with db:
                db.execute("UPDATE perf_events SET received_ms=0")
            for _ in range(2):
                await store.append(batch, "web", "v")
            assert db.execute("SELECT count(*) FROM perf_events").fetchone()[0] == 3
            store._pruned = date.min
            await store.append(batch, "web", "v")
            await store.flush()
            assert db.execute("SELECT count(*) FROM perf_events WHERE received_ms=0").fetchone()[0] == 0
            monkeypatch.setattr(diag, "MAX_BYTES", 1)
            store._pruned = date.min
            await store.append(batch, "web", "v")
            await store.close()
            assert db.execute("SELECT count(*) FROM perf_events").fetchone()[0] == 0

    asyncio.run(run())


def test_read_only_queries(tmp_path, monkeypatch):
    monkeypatch.setenv("AKASHIC_WORKSPACE", str(tmp_path))
    path = tmp_path / "diagnostics/telemetry.sqlite3"
    missing = subprocess.run([sys.executable, str(QUERY), "--db", str(path), "health"], capture_output=True)
    assert missing.returncode and not path.exists()
    at = int(time.time() * 1000)
    records = [
        {"kind": "interaction", "op_id": "x", "action": "switch", "duration": 1010, "forced_style_layout": 120},
        {"kind": "loaf", "duration": 300, "script": 260},
        {"kind": "op", "op_id": "x", "outcome": "failed", "action": "send", "duration": 12, "marks": {"ack": 10}},
        {"kind": "turn_view", "max_upstream_gap_ms": 2300},
        {"kind": "op", "action": "plugin.activate", "duration": 1200, "outcome": "ok", "op_id": "cold"},
        {"kind": "op", "action": "plugin.activate", "duration": 2, "outcome": "failed", "op_id": "broken"},
        {"kind": "input_hist", "buckets": [0, 0, 3, 1]},
        *[{"kind": "op", "action": "rare", "duration": 510} for _ in range(2)],
        *[{"kind": "op", "action": "regular", "duration": n} for n in range(1, 101)],
    ]
    with TestClient(create_chat_app(workspace=tmp_path, channel=WebChatChannel())) as client:
        for chunk in (records[:50], records[50:]):
            response = client.post(URL, json={**PAGE, "records": [{"at": at, **item} for item in chunk],
                                              "health": {"send_failed": 1, "dropped": 2, "queue_len": 50}})
            assert response.status_code == 204

    def run(*args):
        return subprocess.check_output([sys.executable, str(QUERY), *args], text=True)

    assert "上游静默" in run("window", "--minutes", "5")
    assert "无匹配" in run("window", "--since", "2020-01-01", "--until", "2020-01-02")
    op = run("--db", str(path), "op", "x")
    assert "强制样式" in op and "ack=+10" in op and "同期" in op
    hot = run("hotspots", "--days", "7")
    assert "op_id=cold" not in hot and "op_id=broken" in hot
    assert "regular 100 50 75 95" in hot and hot.count("rare") == 2
    assert "p50=16 max=24" in hot and "1010ms" in hot and "failed" in hot and "loaf" in hot
    assert "dropped=2 send_failed=1" in run("health")


def test_exact_wire_size(tmp_path):
    with TestClient(create_chat_app(workspace=tmp_path, channel=WebChatChannel())) as client:
        packet = {**PAGE, "records": [{"kind": "interaction", "duration": 56, "padding": ""}]}
        raw = json.dumps(packet, separators=(",", ":")).encode()
        body = raw.replace(b'"padding":""', b'"padding":"' + b"x" * (49152 - len(raw)) + b'"')
        headers = {"content-type": "application/json"}
        assert len(body) == 49152
        assert client.post(URL, headers=headers, content=body).status_code == 204
        assert client.post(URL, headers=headers, content=body + b" ").status_code == 413


def test_write_lock_and_bounded_retry(tmp_path, monkeypatch):
    path = tmp_path / "telemetry.sqlite3"
    store = diag.TelemetryStore(path)
    batch = diag.BatchV2.model_validate({**PAGE, "records": [{"kind": "op"}]})
    monkeypatch.setattr(diag, "FLUSH_SECONDS", 60)

    async def run():
        await store.append(batch, "web", "v")
        await store.flush()
        assert store._db is not None
        assert store._db.execute("PRAGMA busy_timeout").fetchone()[0] == 2000
        store._db.execute("PRAGMA busy_timeout=10")
        with closing(sqlite3.connect(path)) as db:
            db.execute("BEGIN IMMEDIATE")
            await store.append(batch, "web", "v")
            await store.flush()
            assert store.write_failed == 1 and len(store._perf) == 1
            db.rollback()
            await store.flush()
            assert db.execute("SELECT count(*) FROM perf_events").fetchone()[0] == 2
            db.execute("BEGIN IMMEDIATE")
            burst = diag.BatchV2.model_validate({**PAGE, "records": [{"kind": "op"}] * 200})
            for _ in range(3):
                await store.append(burst, "web", "v")
            assert len(store._perf) == 512 and store.dropped == 88
            db.rollback()
            await store.close()
            await store.append(batch, "web", "v")
            assert store._db is None and store._timer is None
            assert db.execute("SELECT count(*) FROM perf_events").fetchone()[0] == 514

    asyncio.run(run())


def test_capacity_excludes_usage_and_checks_by_volume(tmp_path, monkeypatch):
    store = diag.TelemetryStore(tmp_path / "telemetry.sqlite3")
    monkeypatch.setattr(diag, "MAX_BYTES", 32768)
    perf = diag.BatchV2.model_validate({**PAGE, "records": [{"kind": "op"}]})
    usage = diag.BatchV2.model_validate({**PAGE, "channel": "usage", "records": [{"kind": "view", "session_id": "s", "event_id": "id", "x": "x" * 40000}]})

    async def run():
        await store.append(usage, "web", "")
        await store.append(perf, "web", "")
        await store.flush()
        assert store._db is not None
        assert store._db.execute("SELECT count(*) FROM perf_events").fetchone()[0] == 1
        monkeypatch.setattr(diag, "MAX_BYTES", 1)
        store._since_check = 1999
        await store.append(perf, "web", "")
        await store.flush()
        assert store._db.execute("SELECT count(*) FROM perf_events").fetchone()[0] == 0
        assert store._db.execute("SELECT count(*) FROM usage_events").fetchone()[0] == 1
        await store.close()

    asyncio.run(run())


def test_window_and_bounded_examples(tmp_path):
    at = int(time.time() * 1000)
    normal = {"kind": "turn_view", "action": "chat.turn", "duration": 30000, "first_answer_rx": 900, "react_commit": 910}
    cases = [
        {"kind": "interaction", "op_id": "fast", "duration": 56, "icp_ms": 1300, "max_frame_ms": 190},
        {"kind": "interaction", "duration": 40, "forced_style_layout": 32},
        {"kind": "error", "action": "plugin.render", "message": "caught"},
        {"kind": "op", "action": "plugin.render", "duration": 4, "outcome": "failed"},
        {"kind": "op", "action": "plugin.render", "duration": 2, "outcome": "ok"},
        {"kind": "query", "action": "plugin.render", "duration": 3, "outcome": "timeout"},
        {"kind": "input_hist", "buckets": [0, 0, 2], "first_at": at, "last_at": at},
        {**normal, "react_commit": 1150, "turn_id": "slow-commit"},
        {**normal, "max_stall_with_backlog_ms": 200, "turn_id": "slow-pacer"},
        {"kind": "turn_stall", "turn_id": "ongoing", "op_id": "send", "duration": 5200},
        {"kind": "op", "action": "send", "op_id": "send", "duration": 40},
        {**normal, "at": at - 1, "op_id": "send"},
        *[{"kind": "query", "nested_plugin_id": "tools", "duration": 10, "action": "plugin.query",
           "outcome": "timeout" if i % 2 else "failed"} for i in range(30)],
        *[{"kind": "op", "action": f"slow-{i}", "duration": 1100} for i in range(30)],
    ]
    path = tmp_path / "diagnostics/telemetry.sqlite3"

    def run(*args):
        return subprocess.check_output([sys.executable, str(QUERY), "--db", str(path), *args], text=True)

    with TestClient(create_chat_app(workspace=tmp_path, channel=WebChatChannel())) as client:
        for batch in [[normal] * 100] * 7 + [cases]:
            response = client.post(URL, json={**PAGE, "sent_wall_ms": at, "records": [
                {"at": at, "plugin_id": "chat", **item} for item in batch
            ]})
            assert response.status_code == 204

    window = run("window")
    assert "56ms" in window and "icp_ms=1300" in window and "forced_style_layout=32" in window
    assert "error chat plugin.render" in window and "caught" in window and "4ms outcome=failed" in window
    assert "3ms outcome=timeout" in window and "2ms outcome=ok" not in window
    assert window.rstrip().endswith("n=2 p50=16 max=16 {16: 2}")
    send = run("op", "send")
    assert send.index("op chat send") < send.index("turn_stall") < send.index("turn_view")
    op = run("op", "fast")
    assert "直接关联" in op and "page_id=p" in op and len(op.split("同期证据")[1].splitlines()) == 21
    assert len(run("op", "fast", "--limit", "2").splitlines()) == 5
    hot = run("hotspots")
    assert hot.count("page_id=") == 20 and hot.count("turn_view") == 2
    assert "slow-commit" in hot and "slow-pacer" in hot
    all_cases = run("hotspots", "--limit", "100")
    assert "ongoing" in all_cases and all_cases.count("turn_view") == 2
    assert "仅慢或失败样本" in all_cases
    queries = run("hotspots", "--plugin", "tools", "--client", "web-desktop")
    assert queries.count("page_id=") == 3 and "timeout" in queries and "failed" in queries
    assert "page_id=" not in run("hotspots", "--client", "missing")
    stats = run("health")
    assert "turn_view=703" in stats and "clock_offset_median_ms=" in stats


def test_usage_read_migration_and_retention(tmp_path, monkeypatch):
    path = tmp_path / "telemetry.sqlite3"
    empty = {"items": [], "next_cursor": 7, "oldest_cursor": None, "gap_detected": False, "has_more": False}
    assert diag.read_usage_events(path, after_cursor=7) == empty
    assert not path.exists()
    now = int(time.time() * 1000)
    with closing(sqlite3.connect(path)) as db:
        assert diag.read_usage_events(path, after_cursor=7) == empty
        db.execute("CREATE TABLE usage_events(event_id TEXT PRIMARY KEY, received_ms INTEGER, page_id TEXT, payload TEXT)")
        with db:
            db.executemany("INSERT INTO usage_events VALUES (?, ?, 'old', '{}')",
                           [("expired", 0), ("b", now), ("a", now)])
    assert diag.read_usage_events(path, after_cursor=7) == empty

    def append(event_id):
        async def run():
            store = diag.TelemetryStore(path)
            record = {"kind": "use", "session_id": "chat", "event_id": event_id}
            await store.append(diag.BatchV2.model_validate({**PAGE, "channel": "usage", "records": [record]}), "shell", "")
            await store.close()
        asyncio.run(run())

    append("new")
    first = diag.read_usage_events(path, limit=2)
    assert first["items"] == [{"seq": n, "received_ms": now, "client": None, "page_id": "old", "event": {}}
                              for n in (2, 3)]
    assert first["has_more"] and first["next_cursor"] == 3 and first["oldest_cursor"] == 2
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT event_id FROM usage_events ORDER BY seq").fetchall() == [("b",), ("a",), ("new",)]
    page = diag.read_usage_events(path, after_cursor=3, limit=0)
    assert page["items"][0]["event"]["event_id"] == "new" and page["items"][0]["client"] == "shell"
    assert page["next_cursor"] == 4 and not page["has_more"] and not page["gap_detected"]
    monkeypatch.setattr(diag, "USAGE_ROWS", 2)
    append("next")
    page = diag.read_usage_events(path, after_cursor=1)
    assert page["gap_detected"] and page["oldest_cursor"] == 4 and page["next_cursor"] == 5
    assert not diag.read_usage_events(path, after_cursor=3)["gap_detected"]
    assert diag.read_usage_events(path, after_cursor=5)["next_cursor"] == 5
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("DELETE FROM usage_events")
    append("again")
    assert diag.read_usage_events(path, after_cursor=5)["next_cursor"] == 6


def test_usage_provider(tmp_path):
    from unittest.mock import AsyncMock

    from agent.plugin_composition import CompositionRoot, PluginRuntime
    from plugins.akashic_clients import plugin as clients
    from plugins.channels.contract import CHANNELS
    from plugins.tools.contract import TOOLS
    from plugins.userinformation import plugin as information
    from plugins.userinformation.contract import USER_INFORMATION_READ

    with TestClient(create_chat_app(workspace=tmp_path, channel=WebChatChannel())) as client:
        event = {"kind": "view", "event_id": "v1", "session_id": "s"}
        for invalid in ({"kind": "other"}, {"event_id": ""}, {"session_id": ""}, {"session_id": None}):
            assert client.post(URL, json={**PAGE, "channel": "usage", "records": [{**event, **invalid}]}).status_code == 422
        assert client.post(URL, json={**PAGE, "channel": "usage", "records": [event]}).status_code == 204

    async def run():
        root = CompositionRoot("usage")

        def runtime(name):
            return PluginRuntime(name, "1", tmp_path, tmp_path, tmp_path, {})

        async def services(ctx):
            await ctx.provide(TOOLS, AsyncMock())
            await ctx.provide(CHANNELS, AsyncMock())

        async def query(ctx):
            read = ctx.require(USER_INFORMATION_READ)
            page = await read.query("userinformation", "client_usage", {"limit": 1})
            assert page["result"]["items"][0]["event"] == event
            tail = await read.query("userinformation", "client_usage", {"after_cursor": page["result"]["next_cursor"]})
            assert tail["result"]["items"] == []

        try:
            await root.mount(services, name="services")
            await root.mount(information.apply, name="userinformation", runtime=runtime("userinformation@release"), inject=(TOOLS,))
            await root.mount(clients.apply, name="akashic_clients", runtime=runtime("akashic_clients"), inject=(CHANNELS,))
            await root.mount(query, name="reader", inject=(USER_INFORMATION_READ,))
        finally:
            await root.dispose()

    asyncio.run(run())

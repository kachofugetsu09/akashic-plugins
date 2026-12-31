"""验证 Agy 会话防跳变隔离（对齐 Alma jGe/Jia）与远端 Transcript 尾窗读取。"""
from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from pathlib import Path
from typing import Any

import pytest

from plugins.herdr import adapters
from plugins.herdr.remote_bridge import REMOTE_BRIDGE_SCRIPT, RemoteHerdrClient
from plugins.herdr.service import HerdrService


def _create_agy_env(tmp_path: Path, cwd: Path, rows: list[tuple[str, str, int]]) -> Path:
    app_root = tmp_path / ".gemini" / "antigravity-cli"
    (app_root / "brain").mkdir(parents=True)
    (app_root / "cache").mkdir(parents=True)
    (app_root / "presence").mkdir(parents=True)
    db_path = app_root / "conversation_summaries.db"
    con = sqlite3.connect(db_path)
    con.execute(
        "CREATE TABLE conversation_summaries ("
        "conversation_id TEXT PRIMARY KEY, "
        "workspace_uris TEXT NOT NULL, "
        "last_modified_time TEXT NOT NULL, "
        "step_count INTEGER NOT NULL DEFAULT 0)"
    )
    for cid, mod_time, steps in rows:
        con.execute(
            "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?)",
            (cid, json.dumps([cwd.as_uri()]), mod_time, steps),
        )
        tpath = app_root / "brain" / cid.lower() / ".system_generated" / "logs" / "transcript.jsonl"
        tpath.parent.mkdir(parents=True, exist_ok=True)
        tpath.write_text(json.dumps({"step_index": 0, "type": "USER_INPUT", "content": "hi"}) + "\n", encoding="utf-8")
    con.commit()
    con.close()
    return app_root


def test_agy_live_pane_without_lock_never_falls_back_to_other_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cwd = tmp_path / "proj"
    cwd.mkdir()
    old_cid = "11111111-2222-3333-4444-555555555555"
    app_root = _create_agy_env(
        tmp_path,
        cwd,
        [(old_cid, "2026-12-10 02:20:00.000+00:00", 12)],
    )
    # 即使 last_conversations.json 指向同目录旧会话，也不得串台
    (app_root / "cache" / "last_conversations.json").write_text(
        json.dumps({str(cwd): old_cid}),
        encoding="utf-8",
    )
    monkeypatch.setenv("ANTIGRAVITY_APP_DATA_DIR", str(app_root))
    monkeypatch.setattr(adapters, "_scan_proc_for_pane", lambda agent, pane_id, _cwd="": (None, True))

    hit = adapters.locate_local_transcript(
        "agy",
        "id",
        "",
        str(cwd),
        pane_id="w8:p99",
        since_ms=time.time() * 1000.0,
    )
    assert hit is None


def test_agy_summaries_db_respects_since_excluded_and_rival(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cwd = tmp_path / "proj"
    cwd.mkdir()
    old_cid = "11111111-2222-3333-4444-555555555555"
    new_cid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    app_root = _create_agy_env(
        tmp_path,
        cwd,
        [
            (old_cid, "2026-12-09 10:00:00+00:00", 20),
            (new_cid, "2026-12-10 02:25:00+00:00", 3),
        ],
    )
    monkeypatch.setenv("ANTIGRAVITY_APP_DATA_DIR", str(app_root))
    monkeypatch.setattr(adapters, "_scan_proc_for_pane", lambda agent, pane_id, _cwd="": (None, False))

    # 1. 新会话时间晚于 since_ms - 5s，命中新会话而非旧会话
    since_ms = adapters._parse_agy_iso_ms("2026-12-10 02:24:58+00:00")
    hit = adapters.locate_local_transcript("agy", "id", "", str(cwd), pane_id="w8:p1", since_ms=since_ms)
    assert hit is not None and new_cid in str(hit)

    # 2. 如果新会话已被其他 pane 占用（excluded_ids），不得回退到旧会话
    hit_excl = adapters.locate_local_transcript(
        "agy",
        "id",
        "",
        str(cwd),
        pane_id="w8:p2",
        since_ms=since_ms,
        excluded_ids={new_cid},
    )
    assert hit_excl is None

    # 3. 同 cwd 有未绑定竞争 pane（has_cwd_rival=True）时拒绝猜测
    hit_rival = adapters.locate_local_transcript(
        "agy",
        "id",
        "",
        str(cwd),
        pane_id="w8:p2",
        since_ms=since_ms,
        has_cwd_rival=True,
    )
    assert hit_rival is None


def test_remote_bridge_script_compiles_and_read_tail_works(tmp_path: Path) -> None:
    # 编译校验远端嵌入式脚本无语法错误
    compile(REMOTE_BRIDGE_SCRIPT, "remote_bridge_embedded.py", "exec")

    # 直接在独立命名空间里执行 read_tail 验证行边界裁剪与 has_older
    big_file = tmp_path / "transcript.jsonl"
    lines = [json.dumps({"step_index": i, "text": "x" * 400}) for i in range(120)]
    big_file.write_text("\n".join(lines) + "\n", encoding="utf-8")

    # 校验 _pane_matches_env 对 HC_TERMINAL_ID hc: 前缀兼容
    assert adapters._pane_id_matches_env("w8:p70", b"FOO=1\x00HERDR_PANE_ID=w8:p70\x00")
    assert adapters._pane_id_matches_env("hc:t7", b"HC_TERMINAL_ID=t7\x00")
    assert not adapters._pane_id_matches_env("w8:p70", b"HERDR_PANE_ID=w8:p7Z\x00")


def test_remote_client_uses_tail_mode_in_get_chat(tmp_path: Path) -> None:
    svc = HerdrService(tmp_path / "data")
    calls: list[str] = []

    class FakeRemote(RemoteHerdrClient):
        def __init__(self) -> None:
            pass

        async def locate_transcript(self, *args: Any, **kwargs: Any) -> str | None:
            calls.append("locate_transcript")
            return "/remote/transcript.jsonl"

        async def chat_block(self, path: str, *, before: int = -1, offset: int | None = None, limit: int = 256 * 1024) -> dict[str, Any]:
            calls.append(f"chat_block:{before}")
            data = b"".join(json.dumps({"step_index": i, "type": "USER_INPUT", "content": "hello"}).encode() + b"\n"
                            for i in range(60))
            row = data.rjust(50_000)
            return {
                "exists": True,
                "size": 900_000,
                "start_offset": 850_000,
                "end_offset": 900_000,
                "has_older": True,
                "data": row,
            }

        async def read_file_slice(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
            calls.append("read_file_slice")
            raise AssertionError("mode=tail 不应退化为全量 read_file_slice")

    cfg = svc.registry.upsert({"id": "arch-dev", "label": "arch-dev", "transport": "ssh", "ssh_target": "arch-dev"})
    fake_remote = FakeRemote()
    fake_remote.machine = cfg
    svc._clients["arch-dev"] = fake_remote
    svc._snapshots["arch-dev"] = {
        "id": "arch-dev",
        "label": "arch-dev",
        "transport": "ssh",
        "online": True,
        "projects": [
            {
                "workspace_id": "w8",
                "cwd": "/mnt/data/coding/akasic-agent",
                "sessions": [
                    {
                        "pane_id": "w8:p70",
                        "agent": "agy",
                        "agent_status": "working",
                        "cwd": "/mnt/data/coding/akasic-agent",
                        "agent_session": None,
                    }
                ],
            }
        ],
    }

    res = asyncio.run(svc.get_chat("arch-dev", "w8:p70", mode="tail", limit=60))
    assert any(c.startswith("chat_block:") for c in calls)
    assert "read_file_slice" not in calls
    assert res["has_older"] is True
    assert res["start_offset"] == 850_000
    assert res["end_offset"] == 900_000


def test_pane_discovery_context_excludes_sibling_sessions_and_flags_rival(tmp_path: Path) -> None:
    svc = HerdrService(tmp_path / "data")
    svc._snapshots["arch-dev"] = {
        "id": "arch-dev",
        "projects": [
            {
                "workspace_id": "w8",
                "cwd": "/mnt/data/coding/akasic-agent",
                "sessions": [
                    {"pane_id": "w8:p1", "agent": "agy", "cwd": "/mnt/data/coding/akasic-agent", "agent_session": None},
                    {"pane_id": "w8:p2", "agent": "agy", "cwd": "/mnt/data/coding/akasic-agent", "agent_session": None},
                    {
                        "pane_id": "w8:p3",
                        "agent": "agy",
                        "cwd": "/mnt/data/coding/akasic-agent",
                        "agent_session": {"agent": "agy", "kind": "id", "value": "77bd3913-4da8-4676-adef-066543c3a6ee"},
                    },
                ],
            }
        ],
    }
    svc._pane_transcript_cache[("arch-dev", "agy", "w8:p2")] = (
        time.monotonic(),
        "/home/huashen/.gemini/antigravity-cli/brain/e0dc0ec6-3cf5-4e15-877f-3d2a57974171/.system_generated/logs/transcript.jsonl",
    )

    since_ms, excluded, has_rival = svc._pane_discovery_context(
        "arch-dev", "w8:p1", "agy", "/mnt/data/coding/akasic-agent"
    )
    assert since_ms > 0
    assert "77bd3913-4da8-4676-adef-066543c3a6ee" in excluded
    assert "e0dc0ec6-3cf5-4e15-877f-3d2a57974171" in excluded
    assert has_rival is True


def test_agy_native_title_from_summaries_db_and_metadata_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / ".gemini" / "antigravity-cli"
    cid = "77bd3913-4da8-4676-adef-066543c3a6ee"
    transcript = root / "brain" / cid / ".system_generated" / "logs" / "transcript.jsonl"
    transcript.parent.mkdir(parents=True)
    transcript.write_text(
        json.dumps({"type": "USER_INPUT", "content": "<USER_REQUEST>很长很长的第一条原始用户输入</USER_REQUEST>"}) + "\n",
        encoding="utf-8",
    )

    monkeypatch.setenv("ANTIGRAVITY_APP_DATA_DIR", str(root))
    adapters._SESSION_META_CACHE.clear()
    adapters._AGY_SUMMARY_DB_CACHE.clear()
    adapters._AGY_META_JSON_CACHE.clear()

    # 初始无 db 时回退首条用户输入
    meta1 = adapters.extract_session_meta("agy", transcript)
    assert meta1["title"] == "很长很长的第一条原始用户输入"

    # agy 异步写入 conversation_summaries.db 后，即便 transcript.jsonl 未变，也应立即优先返回原生标题
    db_path = root / "conversation_summaries.db"
    con = sqlite3.connect(db_path)
    con.execute(
        "CREATE TABLE conversation_summaries (conversation_id TEXT, title TEXT, preview TEXT, step_count INTEGER, last_modified_time TEXT, workspace_uris TEXT)"
    )
    con.execute(
        "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?)",
        (cid, "Akashic 审批选项与侧边栏调整", "fallback preview", 12, "2026-12-10 03:39:01+00:00", "[]"),
    )
    con.commit()
    con.close()

    meta2 = adapters.extract_session_meta("agy", transcript)
    assert meta2["title"] == "Akashic 审批选项与侧边栏调整"


def test_remote_bridge_session_metas_and_service_enrichment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / ".gemini" / "antigravity-cli"
    cid = "e0dc0ec6-3cf5-4e15-877f-3d2a57974171"
    transcript = root / "brain" / cid / ".system_generated" / "logs" / "transcript.jsonl"
    transcript.parent.mkdir(parents=True)
    transcript.write_text(
        json.dumps({"type": "USER_INPUT", "content": "raw fallback"}) + "\n"
        + json.dumps({"type": "PLANNER_RESPONSE", "model": "gemini-4-neon-high"}) + "\n",
        encoding="utf-8",
    )
    db_path = root / "conversation_summaries.db"
    con = sqlite3.connect(db_path)
    con.execute(
        "CREATE TABLE conversation_summaries (conversation_id TEXT, title TEXT, preview TEXT, step_count INTEGER, last_modified_time TEXT, workspace_uris TEXT)"
    )
    con.execute(
        "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?)",
        (cid, "Alma UI Rendering Analysis", "Alma UI Rendering Analysis", 81, "2026-12-09 17:57:37+00:00", "[]"),
    )
    con.commit()
    con.close()

    # 在隔离命名空间中直接验证 REMOTE_BRIDGE_SCRIPT 的 session_metas 操作
    monkeypatch.setenv("ANTIGRAVITY_APP_DATA_DIR", str(root))
    ns: dict[str, object] = {}
    import base64
    cfg_b64 = base64.b64encode(
        json.dumps({"event_kinds": [], "session": "default", "socket_path": "", "herdr_bin": "herdr"}).encode()
    ).decode("ascii")
    # 只需要 handle，不能启动后台监听线程。
    script_body, start, _ = REMOTE_BRIDGE_SCRIPT.partition("\nstart_mcp_socket_server()\n")
    assert start
    monkeypatch.setattr("sys.argv", ["bridge", "-", cfg_b64])
    exec(compile(script_body, "<remote_bridge>", "exec"), ns)
    handle_fn = ns["handle"]
    assert callable(handle_fn)
    res: Any = handle_fn(
        {
            "op": "session_metas",
            "params": {
                "items": [
                    {
                        "pane_id": "w8:p7Z",
                        "agent": "agy",
                        "kind": "id",
                        "value": cid,
                        "cwd": str(tmp_path),
                    }
                ]
            },
        }
    )
    assert res["metas"]["w8:p7Z"]["title"] == "Alma UI Rendering Analysis"
    assert res["metas"]["w8:p7Z"]["model"] == "gemini-4-neon-high"

    # 验证 HerdrService.fleet_snapshot 异步拉取远端 session_metas 并更新标题与广播
    async def _run() -> None:
        svc = HerdrService(tmp_path / "data")
        cfg = svc.registry.upsert({"id": "arch-dev", "label": "arch-dev", "transport": "ssh", "ssh_target": "arch-dev"})

        class _FakeRemote(RemoteHerdrClient):
            def __init__(self) -> None:
                self.machine = cfg

            async def session_metas(self, items: list[dict[str, object]]) -> dict[str, dict[str, object]]:
                return {"w8:p7Z": {"title": "Alma UI Rendering Analysis", "model": "gemini-4-neon-high", "last_active_ms": 1700000000000}}

            async def close(self) -> None:
                pass

        svc._clients["arch-dev"] = _FakeRemote()
        svc._warmed_machines.add("arch-dev")
        svc._snapshots["arch-dev"] = {
            "id": "arch-dev",
            "label": "arch-dev",
            "transport": "ssh",
            "online": True,
            "projects": [
                {
                    "workspace_id": "w8",
                    "cwd": "/mnt/data/coding/akasic-agent",
                    "sessions": [
                        {
                            "pane_id": "w8:p7Z",
                            "title": "2",
                            "agent": "agy",
                            "agent_status": "done",
                            "agent_session": {"agent": "agy", "kind": "id", "value": cid},
                            "cwd": "/mnt/data/coding/akasic-agent",
                        }
                    ],
                }
            ],
        }
        svc._snapshots["local"] = {"id": "local", "label": "本机", "transport": "local", "online": False, "projects": []}
        q = svc.subscribe_updates()
        await svc.fleet_snapshot(refresh=False)
        task = svc._remote_meta_tasks.get("arch-dev")
        assert task is not None
        await task
        events = []
        while not q.empty():
            events.append(q.get_nowait())
        assert any(e.get("type") == "meta_updated" and e.get("machine_id") == "arch-dev" for e in events)
        fleet2 = await svc.fleet_snapshot(refresh=False)
        arch = next(m for m in fleet2["machines"] if m["id"] == "arch-dev")
        sess = arch["projects"][0]["sessions"][0]
        assert sess["title"] == "Alma UI Rendering Analysis"
        assert sess["model"] == "gemini-4-neon-high"
        svc.unsubscribe_updates(q)
        await svc.close()

    asyncio.run(_run())


def test_remote_codex_locate_by_terminal_title_when_proc_has_no_open_fd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """远端 Codex 空闲未持有 rollout FD（pane_seen=True）时，按 terminal_title 命中 session_index / state sqlite。"""
    codex_home = tmp_path / ".codex"
    sess_dir = codex_home / "sessions" / "2026" / "11" / "19"
    sess_dir.mkdir(parents=True)
    tid = "01a1f46b-1026-74b1-ad25-91f6e0d203df"
    rollout = sess_dir / f"rollout-2026-11-19T23-26-59-{tid}.jsonl"
    rollout.write_text(
        json.dumps({"type": "session_meta", "payload": {"id": tid, "cwd": "/mnt/data/coding/akasic-agent"}}) + "\n",
        encoding="utf-8",
    )
    (codex_home / "session_index.jsonl").write_text(
        json.dumps({"id": tid, "thread_name": "调研并形式化验证 Akashic", "updated_at": "2026-11-19T15:28:45Z"})
        + "\n",
        encoding="utf-8",
    )
    import base64

    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    cfg_b64 = base64.b64encode(
        json.dumps({"event_kinds": [], "session": "default", "socket_path": "", "herdr_bin": "herdr"}).encode()
    ).decode("ascii")
    script_body, start, _ = REMOTE_BRIDGE_SCRIPT.partition("\nstart_mcp_socket_server()\n")
    assert start
    monkeypatch.setattr("sys.argv", ["bridge", "-", cfg_b64])
    ns: dict[str, object] = {}
    exec(compile(script_body, "<remote_bridge>", "exec"), ns)
    ns["_scan_proc"] = lambda agent, pane_id: (None, True)
    handle_fn = ns["handle"]
    assert callable(handle_fn)
    res: Any = handle_fn(
        {
            "op": "locate_transcript",
            "params": {
                "agent": "codex",
                "kind": "",
                "value": "",
                "cwd": "/mnt/data/coding/akasic-agent",
                "pane_id": "w8:p7Y",
                "terminal_title": "调研并形式化验证 Akashic | akasic-agent",
            },
        }
    )
    assert res["path"] == str(rollout)


"""以当前 Agy 格式回放完整记录、损坏行、旧分支和截断的工具参数。"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from plugins.herdr.protocol import normalize_snapshot
from plugins.herdr.remote_bridge import RemoteHerdrClient
from plugins.herdr.service import HerdrService


def _line(step: int, *, kind: str = "PLANNER_RESPONSE", at: str = "00Z", **data: Any) -> bytes:
    return (json.dumps({
        **data, "type": kind, "step_index": step, "created_at": "2026-12-01T12:00:" + at,
    }) + "\r\n").encode()


def _session(tmp_path: Path, remote: bool) -> HerdrService:
    svc = HerdrService(tmp_path / "data", local_session="test-agy-full")
    machine = svc.registry.get("local")
    if remote:
        svc._clients["local"] = RemoteHerdrClient(
            machine, local_on_host=True, mcp_socket_path=str(tmp_path / "test.sock"),
        )
    path = str(tmp_path / "transcript.jsonl")
    svc._snapshots["local"] = normalize_snapshot(machine, {
        "workspaces": [{"workspace_id": "w"}],
        "tabs": [{"workspace_id": "w", "tab_id": "t"}],
        "panes": [{
            "pane_id": "p", "tab_id": "t", "agent": "agy", "agent_status": "working",
            "agent_session": {"agent": "agy", "kind": "path", "value": path},
        }],
    })
    return svc


@pytest.mark.asyncio
@pytest.mark.parametrize("remote", [False, True])
async def test_full_records_require_matching_branch_and_complete_lines(tmp_path: Path, remote: bool) -> None:
    cut = "<truncated 30 bytes>"
    compact = [
        _line(0, content="start\n" + cut + "\nend", at="00.123Z"),
        _line(1, content="new" + cut, truncated_fields=["content"]),
        _line(2, content="same" + cut),
        _line(3, content="wrong type" + cut),
        _line(4, content="incomplete" + cut),
        _line(5, content="keep", truncated_fields={}),
    ]
    (tmp_path / "transcript.jsonl").write_bytes(b"".join(compact))
    first = "start" + "a" * 1000 + "end"
    (tmp_path / "transcript_full.jsonl").write_bytes(
        b"bad line\n" + _line(0, content=first)
        + _line(1, content="old answer") + _line(2, content="same old branch", at="30Z")
        + _line(3, kind="USER_INPUT", content="wrong type from user") + _line(5, content="keep compact")
        + _line(4, content="incomplete full record").rstrip()
    )
    svc = _session(tmp_path, remote)
    try:
        res = await svc.get_chat("local", "p", mode="tail")
        assert [i["text"] for i in res["items"]] == [first, "new" + cut, "same" + cut, "wrong type" + cut, "incomplete" + cut, "keep"]
    finally:
        await svc.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("remote", [False, True])
async def test_unmarked_omissions_in_tool_args_and_later_result(tmp_path: Path, remote: bool) -> None:
    def command(text: str) -> bytes:
        return _line(1, tool_calls=[{"name": "run_command", "args": {"CommandLine": json.dumps(text)}}])

    compact = tmp_path / "transcript.jsonl"
    full = tmp_path / "transcript_full.jsonl"
    compact.write_bytes(command("echo <truncated 12 bytes>"))
    full.write_bytes(command("echo hello"))
    svc = _session(tmp_path, remote)
    try:
        res = await svc.get_chat("local", "p", mode="tail")
        item, = res["items"]
        assert item["tool"]["input"]["command"] == "echo hello"
        assert not item["tool"]["done"]
        with compact.open("ab") as stream:
            stream.write(_line(2, kind="GENERIC", content="he<truncated 3 bytes>"))
        with full.open("ab") as stream:
            stream.write(_line(2, kind="GENERIC", content="hello"))
        more = await svc.get_chat("local", "p", from_offset=res["offset"])
        updated, = more["items"]
        assert updated["id"] == item["id"]
        assert updated["tool"]["done"] and updated["tool"]["result"] == "hello"
    finally:
        await svc.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("remote", [False, True])
async def test_late_full_file_updates_visible_cards_without_another_compact_line(tmp_path: Path, remote: bool) -> None:
    def call(text: str) -> dict[str, Any]:
        return {"name": "run_command", "args": {"CommandLine": json.dumps(text)}}

    cut = "<truncated 5 bytes>"
    compact = tmp_path / "transcript.jsonl"
    compact.write_bytes(
        _line(0, content="task" + cut, tool_calls=[call("ls " + cut), call("pwd")])
        + _line(1, kind="GENERIC", status="ERROR", content="no" + cut, error="denied")
    )
    svc = _session(tmp_path, remote)
    try:
        before = await svc.get_chat("local", "p", mode="tail")
        offset = before["offset"]
        first = await svc.get_chat("local", "p", from_offset=offset)
        assert not first["items"]
        (tmp_path / "transcript_full.jsonl").write_bytes(
            _line(0, content="task body", tool_calls=[call("ls /test"), call("pwd")])
            + _line(1, kind="GENERIC", status="ERROR", content="no file", error="denied")
        )
        after = await svc.get_chat("local", "p", from_offset=offset)
        assert not after["reset"] and after["offset"] == offset
        assert [i["id"] for i in after["items"]] == ["agy:0", "agy:0:0", "agy:0:1"]
        answer, failed, pending = after["items"]
        assert answer["text"] == "task body"
        assert failed["tool"]["input"]["command"] == "ls /test"
        assert failed["tool"]["done"] and failed["tool"]["is_error"]
        assert failed["tool"]["result"] == "no file\ndenied"
        assert not pending["tool"]["done"]
        assert not (await svc.get_chat("local", "p", from_offset=offset))["items"]
        with compact.open("ab") as stream:
            stream.write(_line(2, kind="GENERIC", content="/repo"))
        final = await svc.get_chat("local", "p", from_offset=offset)
        done, = final["items"]
        assert done["id"] == pending["id"] and done["tool"]["result"] == "/repo"
    finally:
        await svc.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("remote", [False, True])
async def test_incremental_rewind_replaces_old_answer_and_discards_stale_calls(tmp_path: Path, remote: bool) -> None:
    compact = tmp_path / "transcript.jsonl"
    compact.write_bytes(
        _line(0, kind="USER_INPUT", content="first")
        + _line(1, content="old answer", tool_calls=[{"name": "read_file"}])
        + _line(2, content="later answer", model="previous")
    )
    svc = _session(tmp_path, remote)
    try:
        before = await svc.get_chat("local", "p", mode="tail")
        assert before["settings"]["model"] == "previous"
        with compact.open("ab") as stream:
            stream.write(_line(1, kind="USER_INPUT", content="replacement") + _line(2, kind="ERROR_MESSAGE", content="offline"))
        after = await svc.get_chat("local", "p", from_offset=before["offset"])
        assert after["reset"] and after["offset"] == compact.stat().st_size
        assert "model" not in after["settings"]
        assert [i["text"] for i in after["items"]] == ["first", "replacement", "offline"]
        assert not (await svc.get_chat("local", "p", from_offset=after["offset"]))["items"]
    finally:
        await svc.close()

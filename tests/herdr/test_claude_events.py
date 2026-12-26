"""Claude JSONL 的用户输入、队友消息与异步回执必须有各自的来源。"""

import json
from pathlib import Path
from typing import Any

import pytest

from plugins.herdr.adapters import enrich_items_for_ui, extract_session_meta, parse_claude_chunk
from plugins.herdr.remote_bridge import RemoteHerdrClient
from plugins.herdr.service import HerdrService


def lines(*rows: object) -> bytes:
    return b"".join(json.dumps(row, ensure_ascii=False).encode() + b"\n" for row in rows)


@pytest.mark.asyncio
async def test_claude_permission_between_turns_survives_long_tool_outputs(tmp_path: Path) -> None:
    path = tmp_path / "claude.jsonl"
    data = lines(
        {"type": "user", "message": {"content": "第一条问题"}, "permissionMode": "acceptEdits"},
        {"type": "assistant", "message": {"model": "before"}},
        {"type": "progress", "data": "x" * 140000},
        {"type": "permission-mode", "permissionMode": "plan"},
        {"type": "assistant", "message": {"model": "current"}},
        {"type": "progress", "data": "x" * 240000},
        {"type": "user", "permissionMode": "bypassPermissions", "isSidechain": True},
        {"type": "assistant", "message": {"model": "<synthetic>"}},
        {"type": "custom-title", "customTitle": "自定义标题"},
    )
    path.write_bytes(data)
    settings: dict[str, Any] = {}
    items = parse_claude_chunk(data, {}, settings)
    assert [item["text"] for item in items] == ["第一条问题"]
    assert settings == {"model": "current", "permission": "plan"}
    svc = HerdrService(tmp_path / "state")
    bridge = RemoteHerdrClient(svc.registry.get("local"), local_on_host=True, mcp_socket_path=str(tmp_path / "bridge.sock"))
    try:
        remote = await bridge.session_metas([{"pane_id": "p", "agent": "claude", "kind": "path", "value": str(path)}])
        for meta in (extract_session_meta("claude", path), remote["p"]):
            assert meta["title"] == "自定义标题"
            assert {k: meta[k] for k in settings} == settings
    finally:
        await bridge.close()
        await svc.close()
    assert not parse_claude_chunk(lines({"type": "permission-mode", "permissionMode": "dontAsk"}), {}, settings)
    assert settings == {"model": "current", "permission": "dont_ask"}


def test_absorbed_messages_do_not_promote_teammates_or_hidden_reminders_to_user() -> None:
    queued = {"type": "queued_command", "commandMode": "prompt", "prompt": "补充<system-reminder>隐藏</system-reminder>"}
    team = '<teammate-message teammate_id="qa">{"result":"通过"}</teammate-message>'
    items = parse_claude_chunk(lines(
        ["message"], {"type": "user", "message": 42},
        {"type": "attachment", "attachment": queued},
        {"type": "attachment", "attachment": {**queued, "prompt": ""}},
        {"type": "attachment", "attachment": {**queued, "origin": {"kind": "peer"}}},
        {"type": "attachment", "isSidechain": True, "attachment": queued},
        {"type": "attachment", "attachment": {**queued, "prompt": "<task-notification>wait</task-notification>"}},
        {"type": "user", "isVisibleInTranscriptOnly": True, "message": {"content": "internal"}},
        {"type": "user", "message": {"content": "Another Claude session sent a message:\n" + team + team}},
        {"type": "user", "message": {"content": "请解释 " + team}},
    ), {})
    assert [(i["kind"], i["text"]) for i in items] == [
        ("user", "补充"), ("notice", "[队友 qa] 通过"), ("notice", "[队友 qa] 通过"), ("user", "请解释 " + team)
    ]
    assert items[0]["queued"] and items[1]["id"] != items[2]["id"]


def test_command_results_and_warnings_are_not_new_user_turns() -> None:
    command = "<command-name>/model</command-name><command-args>opus</command-args>"
    items = parse_claude_chunk(lines(
        {"type": "system", "subtype": "local_command", "content": command},
        {"type": "user", "message": {"content": "<local-command-stdout>\x1b[31mOK\x1b[0m</local-command-stdout>"}},
        {"type": "system", "subtype": "informational", "level": "warning", "content": "not available"},
        {"type": "system", "subtype": "informational", "level": "info", "content": "internal"},
        {"type": "system", "subtype": "away_summary", "content": "summary (disable recaps in /config)"},
    ), {})
    assert [i["text"] for i in items] == ["/model opus", "OK", "not available", "summary"]
    assert all(i["kind"] == "notice" for i in items)


def test_background_agent_only_finishes_on_its_own_terminal_event() -> None:
    pending: dict[str, dict[str, Any]] = {}
    call = {"type": "tool_use", "id": "call", "name": "Agent", "input": {"description": "review"}}
    ack = {"type": "tool_result", "tool_use_id": "call", "content": "Async agent launched"}
    initial = enrich_items_for_ui(parse_claude_chunk(lines(
        {"type": "assistant", "uuid": "a", "message": {"content": [call]}},
        {"type": "user", "message": {"content": [ack]}, "toolUseResult": {"status": "async_launched"}},
    ), pending))
    assert not initial[0]["tool"]["done"]
    event = (
        "<task-notification><tool-use-id>call</tool-use-id><status>failed</status>"
        "<summary>check</summary><output-file>/untrusted</output-file><result>A &amp; B</result></task-notification>"
    )
    other = parse_claude_chunk(lines({"type": "user", "message": {"content": event.replace("call", "other")}}), pending)
    assert other[0]["kind"] == "notice" and not pending["call"]["tool"]["done"]
    final = enrich_items_for_ui(parse_claude_chunk(lines({"type": "user", "message": {"content": event}}), pending))
    assert final[0]["id"] == "a" and final[0]["tool"]["task_summary"]["state"]["tone"] == "error"
    assert final[0]["tool"]["result"] == "A & B"
    assert final[1]["kind"] == "notice" and "/untrusted" not in final[1]["text"]

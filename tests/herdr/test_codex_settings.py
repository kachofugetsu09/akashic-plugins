"""Codex 会话内换设置时，事件流、列表与历史翻页看到同一份当前设置。"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from plugins.herdr.adapters import extract_session_meta, parse_codex_chunk
from plugins.herdr.protocol import normalize_snapshot
from plugins.herdr.remote_bridge import RemoteHerdrClient
from plugins.herdr.service import HerdrService


def _settings(**values: Any) -> bytes:
    payload = {"type": "thread_settings_applied", "thread_settings": values}
    return (json.dumps({"type": "event_msg", "payload": payload}) + "\n").encode()


def test_settings_apply_between_turns_and_preserve_legacy_partial_changes() -> None:
    settings: dict[str, Any] = {}
    stream = _settings(model="sol", service_tier="priority", reasoning_effort="low")
    assert not parse_codex_chunk(stream, {}, settings)
    assert settings == {"model": "sol", "speed": "fast", "effort": "low"}
    parse_codex_chunk(b'{"type":"event_msg","payload":{"type":"thread_settings_applied","effort":"high"}}', {}, settings)
    assert settings == {"model": "sol", "speed": "fast", "effort": "high"}
    parse_codex_chunk(_settings(service_tier="default"), {}, settings)
    assert settings["speed"] == "default"


@pytest.mark.parametrize(("policy", "sandbox", "reviewer", "expected"), [
    ("on-request", "read-only", "user", "plan"),
    ("on-request", "workspace-write", "user", "on_request"),
    ("on-request", "workspace-write", "auto_review", "auto_review"),
    ("on-request", "workspace-write", "guardian_subagent", "auto_review"),
    ("never", "workspace-write", "user", "never"),
    ("never", "danger-full-access", "user", "bypass"),
    ("never", "", "user", "on_request"),
])
def test_codex_permission_matches_actual_sandbox(policy: str, sandbox: str, reviewer: str, expected: str) -> None:
    settings: dict[str, Any] = {}
    record = {"type": "turn_context", "payload": {
        "approval_policy": policy, "sandbox_policy": {"type": sandbox}, "approvals_reviewer": reviewer,
    }}
    parse_codex_chunk(json.dumps(record).encode(), {}, settings)
    assert settings["permission"] == expected


@pytest.mark.asyncio
async def test_settings_match_across_live_history_and_bridge(tmp_path: Path) -> None:
    old = b'{"type":"turn_context","payload":{"model":"before","effort":"low"}}\n'
    path = tmp_path / "codex.jsonl"
    profile = {"type": "managed", "network": "restricted", "file_system": {
        "type": "restricted", "entries": [{"path": {"type": "special", "value": {"kind": "root"}}, "access": "read"}],
    }}
    path.write_bytes(old + _settings(
        model="sol", service_tier="ultrafast", reasoning_effort="medium",
        approval_policy="on-request", approvals_reviewer="user", permission_profile=profile,
    ))
    svc = HerdrService(tmp_path / "data", local_session="test-codex-settings")
    machine = svc.registry.get("local")
    svc._snapshots["local"] = normalize_snapshot(machine, {
        "workspaces": [{"workspace_id": "w"}],
        "tabs": [{"workspace_id": "w", "tab_id": "t"}],
        "panes": [{
            "pane_id": "p", "tab_id": "t", "agent": "codex", "agent_status": "working",
            "agent_session": {"agent": "codex", "kind": "path", "value": str(path)},
        }],
    })
    bridge = RemoteHerdrClient(machine, local_on_host=True, mcp_socket_path=str(tmp_path / "test.sock"))
    try:
        current = await svc.get_chat("local", "p", mode="tail")
        assert current["settings"] == {"model": "sol", "effort": "medium", "speed": "ultrafast", "permission": "plan"}
        with path.open("ab") as stream:
            stream.write(_settings(model="astra", reasoning_effort="persistent", service_tier="default"))
        live = await svc.get_chat("local", "p", from_offset=current["offset"])
        older = await svc.get_chat("local", "p", before=len(old))
        expected = {"model": "astra", "effort": "persistent", "speed": "default", "permission": "plan"}
        assert live["settings"] == older["settings"] == expected
        meta = extract_session_meta("codex", path)
        remote = await bridge.session_metas([{"agent": "codex", "kind": "path", "value": str(path), "pane_id": "p"}])
        for actual in (meta, remote["p"]):
            pane = {"agent": "codex", "model": "before", "effort": "low"}
            svc._apply_session_meta(pane, actual)
            assert {k: pane[k] for k in expected} == expected
    finally:
        await bridge.close()
        await svc.close()

"""用真实进程启动标记验证 Claude 会话注册和窗格归属。"""
import json
import os
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from plugins.herdr.foreground import foreground_profile
from plugins.herdr.service import HerdrService


@pytest.mark.skipif(not Path("/proc/self/stat").is_file(), reason="需要 Linux 进程启动标记")
def test_claude_requires_a_unique_live_foreground_registration(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    pid = os.getpid()
    path = sessions / f"{pid}.json"
    start = Path("/proc/self/stat").read_text().rsplit(")", 1)[1].split()[19]
    info = {"foreground_processes": [{"name": "node", "pid": pid}]}
    record = {"pid": pid, "sessionId": str(uuid4()), "procStart": start}
    path.write_text(json.dumps(record))
    assert foreground_profile("claude", info) == {"id": record["sessionId"]}
    for change in ({"pid": pid + 1}, {"procStart": "0"}, {"sessionId": "../other"}, {"kind": "bg"}):
        path.write_text(json.dumps({**record, **change}))
        assert not foreground_profile("claude", info)
    path.write_text('{"sessionId":')
    assert not foreground_profile("claude", info)
    path.write_text(json.dumps(record))
    parent = os.getppid()
    start = Path(f"/proc/{parent}/stat").read_text().rsplit(")", 1)[1].split()[19]
    (sessions / f"{parent}.json").write_text(json.dumps({"pid": parent, "sessionId": str(uuid4()), "procStart": start}))
    assert not foreground_profile("claude", {"foreground_processes": [{"pid": pid}, {"pid": parent}]})


@pytest.mark.asyncio
async def test_missing_claude_session_can_read_its_own_chat_without_guessing_by_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    folder = tmp_path / "projects" / "-demo"
    folder.mkdir(parents=True)
    first, other = str(uuid4()), str(uuid4())
    for sid in (first, other):
        (folder / f"{sid}.jsonl").write_text(json.dumps({"type": "user", "message": {"content": sid}}) + "\n")
    svc = HerdrService(tmp_path / "state")
    pane: dict[str, Any] = {"pane_id": "p", "agent": "claude", "tab_id": "t", "cwd": "/demo", "agent_status": "working"}
    client = svc._client_for("local")
    monkeypatch.setattr(client, "snapshot", AsyncMock(return_value={
        "workspaces": [{"workspace_id": "w"}],
        "tabs": [{"workspace_id": "w", "tab_id": "t"}],
        "panes": [pane],
    }))
    foreground = AsyncMock(side_effect=[{}, {"id": first}])
    monkeypatch.setattr(client, "foreground_profile", foreground)
    await svc.refresh_machine("local")
    assert not (await svc.get_chat("local", "p"))["items"]
    await svc.refresh_machine("local")
    assert (await svc.get_chat("local", "p"))["items"][0]["text"] == first
    pane["agent_session"] = {"agent": "claude", "kind": "id", "value": other}
    await svc.refresh_machine("local")
    assert (await svc.get_chat("local", "p"))["items"][0]["text"] == other
    assert foreground.await_count == 2
    await svc.close()

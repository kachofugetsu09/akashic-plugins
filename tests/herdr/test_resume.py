from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import pytest

from plugins.herdr.foreground import foreground_profile
from plugins.herdr.protocol import HerdrError
from plugins.herdr.service import HerdrService


def test_resume_uses_unique_open_session_and_only_its_launch_settings() -> None:
    info = {"foreground_processes": [
        {"name": "sh", "pid": 10},
        {"name": "agy", "pid": 11, "argv": ["agy", "--mode", "plan", "--model", "hydrogen", "private"]},
    ]}
    with patch("plugins.herdr.foreground._foreground_ids", return_value={"a"}):
        assert foreground_profile("agy", info) == {"id": "a", "permission": "plan", "model": "hydrogen"}
        assert foreground_profile("codex", info) == {}
    with patch("plugins.herdr.foreground._foreground_ids", return_value={"a", "b"}):
        assert foreground_profile("agy", info) == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("issue", ["input_in_use", "agent_busy", "pane_changed"])
async def test_resume_never_interrupts_draft_work_or_another_session(tmp_path: Path, issue: str) -> None:
    svc = HerdrService(tmp_path)
    pane = {"pane_id": "p", "agent": "codex", "terminal_id": "t", "agent_status": "idle",
            "agent_session": {"value": "a"}, "launch_settings": {"id": "a"}}
    status = "working" if issue == "agent_busy" else "idle"
    client = Mock(
        call=AsyncMock(side_effect=[{"pane": {**pane, "agent_status": status}}, {"read": {"text": "› draft"}}]),
        foreground_profile=AsyncMock(return_value={"id": "b" if issue == "pane_changed" else "a"}),
    )
    with pytest.raises(HerdrError) as error:
        await svc._resume_pane(client, pane, [])
    assert error.value.code == issue
    assert all(c.args[0] in {"pane.get", "pane.read"} for c in client.call.await_args_list)


@pytest.mark.asyncio
@pytest.mark.parametrize("same_session", [False, True])
async def test_resume_waits_for_the_original_id_before_committing(tmp_path: Path, same_session: bool) -> None:
    svc = HerdrService(tmp_path)
    pane = {"pane_id": "p", "agent": "agy", "agent_status": "idle", "agent_session": {"value": "a"}}
    live = {**pane, "agent_session": {"value": "a" if same_session else "b"}}
    client = Mock(machine=svc.registry.get("local"), call=AsyncMock())
    with (
        patch.object(svc, "_stop_pane_agent_and_wait", AsyncMock(return_value=True)),
        patch.object(svc, "_fetch_live_pane", AsyncMock(side_effect=[None, live])),
        patch("plugins.herdr.service.asyncio.sleep", AsyncMock()),
    ):
        if same_session:
            await svc._resume_pane(client, pane, ["--conversation", "a"])
        else:
            with pytest.raises(HerdrError) as error:
                await svc._resume_pane(client, pane, ["--conversation", "a"])
            assert error.value.code == "pane_changed"
    client.call.assert_awaited_once()

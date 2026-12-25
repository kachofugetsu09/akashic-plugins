from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import pytest

from plugins.herdr.foreground import foreground_profile
from plugins.herdr.protocol import HerdrError
from plugins.herdr.service import HerdrService


def test_agy_reads_last_complete_mode_on_the_current_process(tmp_path: Path) -> None:
    log = tmp_path / "log/cli-20261226_012345.log"
    log.parent.mkdir()
    header = "I1226 03:03:23.140729       1 manager.go:2345] SetCycleMode called: "
    log.write_text(header + "accept-edits\n" + "x" * 4096 + header + "auto\n" + header + "plan")
    info = {"foreground_processes": [
        {"pid": 12, "name": "agy", "argv": ["agy", "--mode", "plan"]},
        {"pid": 13, "name": "agy", "argv": ["agy", "--mode", "auto"]},
    ]}
    with (
        patch("plugins.herdr.foreground._foreground_ids", side_effect=lambda pid, _: {"a"} if pid == 12 else set()),
        patch("plugins.herdr.foreground.Path", return_value=log),
        patch("plugins.herdr.foreground.os.readlink", return_value=str(log)),
    ):
        assert foreground_profile("agy", info) == {"id": "a", "permission": "accept-edits"}
        log.write_text(header + "plan\n" + header + "\n")
        assert foreground_profile("agy", info)["permission"] == "default"


@pytest.mark.asyncio
async def test_agy_restart_rechecks_mode_even_with_hook_metadata(tmp_path: Path) -> None:
    svc = HerdrService(tmp_path)
    pane = {"id": "local/p", "terminal_id": "t", "pane_id": "p", "agent": "agy", "agent_status": "idle",
            "agent_session": {"value": "a"}, "model": "test", "effort": "low"}
    svc._pane_settings["local/p"] = {"permission": "default"}
    client = Mock(
        call=AsyncMock(return_value={"agents": [pane]}),
        foreground_profile=AsyncMock(side_effect=[
            {"id": "a", "permission": "accept-edits"}, {"id": "a", "permission": "plan"},
            {"id": "other", "permission": "auto"},
        ]),
    )
    await svc._sample_foreground(client, pane)
    await svc._sample_foreground(client, pane)
    assert svc._pane_settings["local/p"]["permission"] == "accept_edits"
    with patch.object(svc, "_client_for", return_value=client):
        live = await svc._fetch_live_pane("local", "p")
        assert live and svc._resolve_effective_settings("local", "p", live, "agy")["permission"] == "plan"
        with pytest.raises(HerdrError, match="前台进程"):
            await svc._fetch_live_pane("local", "p")

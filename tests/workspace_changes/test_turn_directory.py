from collections.abc import Mapping
from contextlib import closing, nullcontext
from pathlib import Path
import subprocess
from types import SimpleNamespace
from typing import cast
from unittest.mock import Mock

import pytest

from agent.plugin_composition import Context
from plugins.host_execution.contract import PROCESSES
from plugins.host_execution.files import Files
from plugins.host_execution.processes import PluginProcesses
from plugins.ledger.contract import MESSAGE_CATALOG, OWNER_STATE, Input, Output, SessionAttributes
from plugins.ledger.log import MessageLog
from plugins.ledger.services import OwnerState
from plugins.turn_projection.plugin import TURN_PROJECTION, TurnProjection
from plugins.working_directory.contract import WORKING_DIRECTORY
from plugins.working_directory.working_directory import WorkingDirectories
from plugins.workspace_changes.changes import WorkspaceChanges


@pytest.mark.asyncio
async def test_start_tracking_after_directory_switch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Unset sessions skip projection. Later turns track the selected Git repository."""
    monkeypatch.setenv("AKASHIC_EXECUTION_MODE", "local")
    with closing(MessageLog(tmp_path / "sessions.db")) as log:
        store = log.owner("directories")
        directories = WorkingDirectories(store, Files())
        processes = PluginProcesses()
        projection = Mock(wraps=TurnProjection())
        services = {
            WORKING_DIRECTORY: directories, MESSAGE_CATALOG: log.catalog(),
            TURN_PROJECTION: projection, OWNER_STATE: OwnerState(log), PROCESSES: processes,
        }
        ctx = cast(Context, SimpleNamespace(
            require=services.__getitem__, runtime_scope=nullcontext, data_root=tmp_path,
            require_runtime_identity=lambda *_: SimpleNamespace(plugin_id="workspace_changes"),
            borrow=lambda _: nullcontext(None),
        ))
        windows = WorkspaceChanges(ctx).windows
        inputs = log.writer("s", author="user", source="chat", body_types=(Input,), content={})
        outputs = log.writer("s", author="bot", source="chat", body_types=(Output,), content={})
        try:
            # 1. Both missing and explicitly unset directories skip the same open input.
            first = inputs.append("first", Input(()))
            assert await windows._open_window("s", "chat", first.seq) is None
            store.transact(lambda tx: directories.initialize("s", SessionAttributes(), tx))
            assert await windows._open_window("s", "chat", first.seq) is None
            projection.project.assert_not_called()
            outputs.append("ignored", Output((), "complete"))
            assert (await windows.by_message("s", "ignored"))["phase"] == "unavailable"

            # 2. A new selection must take effect on the next input, including a switch.
            for name in ("one", "two"):
                repo = tmp_path / name
                subprocess.run(["git", "init", "-q", str(repo)], check=True)
                await directories.switch(name, {
                    "session_id": "s", "path": str(repo), "expected_version": directories.snapshot("s").revision,
                })
                head = inputs.append(name, Input(())).seq
                key = await windows._open_window("s", "chat", head)
                assert key is not None
                assert await windows._open_window("s", "chat", head) is None
                (repo / name).write_text("new line\n")
                answer = "answer-" + name
                outputs.append(answer, Output((), "complete"))
                await windows._end(key)
                view = await windows.by_message("s", answer)
                assert view["error"] is None
                assert view["files"] == ({"path": name, "status": "A", "added": 1, "removed": 0},)

            # 3. A configured non-repository still gets an error record.
            await directories.switch("plain", {
                "session_id": "s", "path": str(tmp_path), "expected_version": directories.snapshot("s").revision,
            })
            key = await windows._open_window("s", "chat", inputs.append("plain", Input(())).seq)
            assert key is not None
            outputs.append("plain-answer", Output((), "complete"))
            await windows._end(key)
            error = (await windows.by_message("s", "plain-answer"))["error"]
            assert isinstance(error, Mapping) and error["reason"] == "not_repository"
        finally:
            await processes.close()

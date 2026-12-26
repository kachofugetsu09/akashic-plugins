"""不同 Herdr 服务可同时分配同一个 pane_id，标题也不是唯一键。"""
from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from uuid import uuid4

import pytest

from plugins.herdr.adapters import locate_local_transcript
from plugins.herdr.machines import default_local_machine
from plugins.herdr.remote_bridge import RemoteHerdrClient


@pytest.mark.skipif(not Path("/proc/self/fd").exists(), reason="需要 Linux 前台进程文件")
@pytest.mark.asyncio
async def test_codex_live_rollout_wins_over_same_title_and_same_pane_in_other_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "codex"
    sessions = home / "sessions"
    sessions.mkdir(parents=True)
    monkeypatch.setenv("CODEX_HOME", str(home))
    pane_id = f"w{os.getpid()}:p2"
    other_id = str(uuid4())
    title = "review the project"
    (home / "session_index.jsonl").write_text(json.dumps({"id": other_id, "thread_name": title}) + "\n")
    our_path = sessions / f"rollout-current-{uuid4()}.jsonl"
    other_path = sessions / f"rollout-other-{other_id}.jsonl"
    procs: list[asyncio.subprocess.Process] = []
    bridge = RemoteHerdrClient(
        default_local_machine(session="first"), local_on_host=True, mcp_socket_path=str(tmp_path / "bridge.sock"),
    )
    try:
        for name, path in [("first", our_path), ("second", other_path)]:
            proc = await asyncio.create_subprocess_exec(
                sys.executable, "-u", "-c",
                "import sys; f = open(sys.argv[1], 'a'); print('ready'); sys.stdin.read()",
                str(path), "codex",
                env=dict(os.environ, HERDR_PANE_ID=pane_id, HERDR_SESSION=name),
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            )
            procs.append(proc)
            assert proc.stdout and await proc.stdout.readline() == b"ready\n"
        os.utime(our_path, (1, 1))
        for heading in ("", title):
            local = locate_local_transcript(
                "codex", "id", "", str(tmp_path), pane_id, heading, herdr_session="first", has_cwd_rival=True,
            )
            remote = await bridge.locate_transcript(
                "codex", "id", "", str(tmp_path), pane_id=pane_id, terminal_title=heading, has_cwd_rival=True,
            )
            assert local == our_path and remote == str(our_path)
        # 同目录另一份记录仍在。旧文件已消失时不能仅凭相同标题选中它。
        our_path.rename(tmp_path / "inactive.jsonl")
        assert locate_local_transcript(
            "codex", "id", "", str(tmp_path), pane_id, title, herdr_session="first", has_cwd_rival=True,
        ) is None
        assert await bridge.locate_transcript(
            "codex", "id", "", str(tmp_path), pane_id=pane_id, terminal_title=title, has_cwd_rival=True,
        ) is None
    finally:
        for proc in procs:
            if proc.stdin:
                proc.stdin.close()
            await proc.wait()
        await bridge.close()

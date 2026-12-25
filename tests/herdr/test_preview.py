"""跨页提问的本机与轻桥一致性。"""

import json
from pathlib import Path

import pytest

from plugins.herdr.adapters import parse_transcript_chunk
from plugins.herdr.client import LocalHerdrClient
from plugins.herdr.protocol import MachineConfig
from plugins.herdr.remote_bridge import RemoteHerdrClient


@pytest.mark.asyncio
@pytest.mark.parametrize("agent", ["claude", "agy"])
async def test_task_inputs_respect_snapshot_and_hide_media(tmp_path: Path, agent: str) -> None:
    log = tmp_path / "session.jsonl"
    if agent == "claude":
        rows = [
            {"type": "user", "message": {"content": [
                {"type": "text", "text": "current"}, {"type": "image", "source": {"data": "A" * 400000}},
            ]}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "content": "Z" * 360000}]}},
        ]
    else:
        rows = [
            {"type": "USER_INPUT", "step_index": 1, "content": "current"},
            {"type": "USER_INPUT", "step_index": 5, "content": "obsolete"},
            {"type": "PLANNER_RESPONSE", "step_index": 2, "content": "Z" * 360000},
        ]
    data = b"".join(json.dumps(r).encode() + b"\n" for r in rows)
    log.write_bytes(data + data.replace(b"current", b"later"))
    cfg = MachineConfig("local", "local", "local")
    client = LocalHerdrClient(cfg)
    remote = RemoteHerdrClient(cfg, local_on_host=True)
    try:
        raw = await client.task_inputs(str(log), agent, len(data))
        assert raw == await remote.task_inputs(str(log), agent, len(data))
        assert len(raw) < 1024
        assert [r["text"] for r in parse_transcript_chunk(agent, raw, {}) if r["kind"] == "user"] == ["current"]
    finally:
        await remote.close()

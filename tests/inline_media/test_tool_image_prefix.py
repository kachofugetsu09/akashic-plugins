"""读图工具返回的新句柄不能改变仍在等待工具结果的请求前缀。"""
from datetime import UTC, datetime
from functools import partial
import json
from pathlib import Path
import shutil

from PIL import Image
import pytest

from agent.plugin_composition import ServiceKey
from plugins.channels.contract import CHANNEL_INPUT_V2, ChannelInboundMessage
from plugins.ledger.contract import ToolResult
from plugins.openai_compatible.driver import _BoundChat
from tests.test_background_jobs import _finished, _rows_until
from tests.test_default_reply import application, live_root


def _image_sources(root: Path, *, vision: bool) -> None:
    shutil.copytree(Path(__file__).parents[2] / "plugins/inline_media", root / "inline_media")
    provider = root / "test_provider/plugin.py"
    code = provider.read_text()
    if vision:
        code = code.replace(
            "ModelCapabilities(context_window=10000)",
            'ModelCapabilities(context_window=10000, input_modalities=("text", "image"))',
        )
    provider.write_text(code.replace(
        'if len(calls) == 1:\n                return LLMResponse(None, [ToolCall("provider-call", "write_evidence", {})])',
        '''if len(calls) <= 2:
                batch = [ToolCall(f"read-{len(calls)}", "read_file", {"path": "demo.jpg"})]
                if len(calls) == 2:
                    batch.append(ToolCall("parallel", "read_file", {"path": "note.txt"}))
                return LLMResponse(None, batch)
            if len(calls) == 3:
                return LLMResponse(None, [ToolCall("text", "read_file", {"path": "note.txt"})])''',
    ))


@pytest.mark.asyncio
@pytest.mark.parametrize("vision", [True, False])
async def test_tool_images_extend_wire_prefix_and_keep_handles(tmp_path: Path, vision: bool) -> None:
    sources = partial(_image_sources, vision=vision)
    async with application(tmp_path, replying=True, shell=True, extra_sources=sources) as (log, host):
        Image.new("RGB", (32, 32), "red").save(tmp_path / "workspace/demo.jpg")
        (tmp_path / "workspace/note.txt").write_text("text only")
        async with live_root(host) as root:
            calls = root.context.require(ServiceKey("fixture.calls"))
            send = root.context.require(CHANNEL_INPUT_V2)
            await send("test:room", "u1", ChannelInboundMessage(
                "test", "user", "room", "read", datetime.now(UTC), {},
            ))
            rows = await _rows_until(log, lambda rows: _finished(rows, 1))
            results = [m for m in rows if isinstance(m.body, ToolResult)]
            assert [m.body.outcome for m in results] == ["success"] * 4
            images = [m for m in results if m.body.parts[-1].kind == "artifact_ref"]
            assert len(images) == 2
            assert len(calls) == 4
            previous = []
            for i, request in enumerate(calls):
                wire = json.loads(_BoundChat._encode_rows(None, request.messages, request.system_prompt, False))
                assert wire[:len(previous)] == previous
                if i in (1, 2):
                    caller, tool, *tail = wire[len(previous):]
                    handle = f"img-{images[i - 1].seq}-1"
                    assert caller["tool_calls"][0]["id"] == tool["tool_call_id"] == f"read-{i}"
                    assert handle in str(tool["content"])
                    if i == 2:
                        parallel = tail.pop(0)
                        assert parallel["tool_call_id"] == "parallel"
                        assert "text only" in str(parallel) and handle not in str(parallel)
                    if vision:
                        pictures, = tail
                        assert pictures["role"] == "user"
                        label, image = pictures["content"]
                        assert tool["tool_call_id"] in label["text"]
                        assert image["image_url"]["url"].startswith("data:image/jpeg;base64,")
                    else:
                        assert not tail and "image_status" in str(tool)
                previous = wire
            assert "text only" in str(previous[-1])
            await send("test:room", "u2", ChannelInboundMessage(
                "test", "user", "room", "again", datetime.now(UTC), {},
            ))
            await _rows_until(log, lambda rows: _finished(rows, 2))
            assert f"img-{images[1].seq}-1" in str(calls[-1].messages[-1])

"""同一冻结行跨绑定使用时，摘要、请求协议和容量各自保持原有语义。"""
from contextlib import aclosing, closing
from dataclasses import replace
import hashlib
import importlib
import json
import sys
from unittest.mock import patch
from typing import Any

import httpx
import pytest

from plugins.models import contract as c
from plugins.models.composition import measure
from plugins.models.contract import ModelContinuation, ModelRequest, RequestSource, tools_chars
from plugins.models.settings import AddConnection
from plugins.models.store import ModelsStore, _request_digest
from plugins import openai_compatible
from plugins.openai_compatible import driver


def compact(value: object, *, sort: bool = False) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=sort,
                      default=dict, allow_nan=False).encode()


def test_driver_reload_with_legacy_models_contract(monkeypatch: pytest.MonkeyPatch) -> None:
    """模型合同等待重启时，单独重载的驱动仍按原字符数估算并共享缓存。"""
    assert driver.tools_chars is tools_chars
    monkeypatch.delattr(c, "tools_chars")
    monkeypatch.delattr(openai_compatible, "driver")
    monkeypatch.delitem(sys.modules, driver.__name__)
    reloaded = importlib.import_module(driver.__name__)

    tools = ModelRequest([], tools=[{"name": "查找😀"}, {"name": "读", "args": {"a": None}}]).tools
    expected = len(compact(tools).decode())
    assert reloaded.tools_chars(()) == 2
    with patch.object(json, "dumps", wraps=json.dumps) as dumps:
        assert reloaded.tools_chars(tools) == expected
        assert dumps.call_count == len(tools)
        assert reloaded.tools_chars(tools) == tools_chars(tools) == expected
        assert dumps.call_count == len(tools)


def test_frozen_wire_and_digest_use_distinct_encodings():
    messages = [{"role": "assistant", "content": "好\n😀"}]
    tools = [{"type": "function", "function": {"name": "找", "parameters": {"z": 1, "a": None}}}]
    request = ModelRequest(messages, tools, tool_choice={"type": "function", "function": {"name": "找"}},
                           max_retry_wait=2.5, max_attempts=3, reduce_on_empty=True,
                           continuation=ModelContinuation("id", {"z": 1, "a": [False, "好"]}))
    expected = compact(dict(messages=messages, tools=tools, tool_choice=request.tool_choice,
                            max_output_tokens=0, system_prompt="", prompt_cache_key=None, disable_reasoning=False,
                            max_retry_wait=2.5, max_attempts=3, reduce_on_empty=True,
                            continuation={"binding_id": "id", "payload": {"z": 1, "a": [False, "好"]}}), sort=True)
    for cache in ({}, None, {}):
        assert _request_digest(request, cache) == hashlib.sha256(expected).hexdigest()
        assert driver._json_dumps_bytes(request.tools[0]) == compact(tools[0])
        assert tools_chars(request.tools) == len(compact(tools).decode())


@pytest.mark.asyncio
async def test_reasoning_mode_does_not_leak_between_bindings(tmp_path, monkeypatch):
    """同一冻结请求跨驱动配置和开关，核对 HTTPX 实际收到的每一个字节。"""
    sent: list[bytes] = []

    def capture(request: httpx.Request):
        sent.append(request.content)
        return httpx.Response(200, content=b'data: {"choices":[{"delta":{"content":"ok"}}]}\n\ndata: [DONE]\n')

    def client(config):
        return httpx.AsyncClient(base_url=config.base_url, transport=httpx.MockTransport(capture))

    monkeypatch.setattr(driver, "_client", client)
    descriptor = c.BoundModelDescriptor(
        "b", "s", 1, "m", "c", "openai-compatible", "1", "a", "demo", "chat", "high",
        c.ModelCapabilities(), c.CapabilitySources(), "digest",
    )
    request = ModelRequest([{"role": "assistant", "content": "回答"}], tools=[
        {"type": "function", "function": {"name": "find", "parameters": {"z": 0, "a": True}}},
    ])
    url = "https://example.invalid"
    with closing(ModelsStore(tmp_path / "registry", tmp_path / "backup")) as store:
        store.initialize()
        store.add_connection(AddConnection(0, "c", "local", "openai-compatible", url, "a", {"api_key": "test"}))
        for mode, disabled in (("deepseek", False), ("none", False), ("deepseek", True), ("deepseek", False)):
            spec = c.DriverConnectionDescriptor("c", "local", "openai-compatible", url, "a", {"thinking_format": mode})
            async with aclosing(await driver._open(spec, store.credential_handle("c", "a"))) as opened:
                result = await opened.bind_chat(descriptor, {}).complete(replace(request, disable_reasoning=disabled))
                assert result.content == "ok"
            row = dict(request.messages[0])
            if mode == "deepseek" and not disabled:
                row["reasoning_content"] = ""
            body: dict[str, Any] = dict(model="demo", messages=[row], tools=request.tools, tool_choice="auto")
            if disabled:
                body["thinking"] = {"type": "disabled"}
            else:
                body["reasoning_effort"] = "high"
            body.update(stream=True, stream_options={"include_usage": True})
            assert sent[-1] == compact(body)


def test_mutable_sources_and_rows_are_measured_again():
    tool: dict[str, Any] = {"name": "短"}
    row: dict[str, Any] = {"role": "user", "content": "短"}
    request = ModelRequest([], sources=(RequestSource("tools", "t", tools=(tool,)),))
    before = measure(request)
    original = driver._compile_chat_row(row, False)
    row["content"] = tool["name"] = "长" * 50
    assert measure(request) != before
    assert driver._compile_chat_row(row, False) != original
    assert tools_chars([tool]) == len(compact([tool]).decode())


@pytest.mark.asyncio
async def test_sse_whitespace_and_choice_error_after_progress():
    wire = b'data:\t{"choices":[{"delta":{"content":"a"}}]}  \n\ndata: {"choices":[{"error":{"message":"broken"}}]}\n'
    with pytest.raises(c.StreamReadError) as failure:
        await driver._consume_stream(httpx.Response(200, content=wire), None)
    assert failure.value.response_delta_seen
    assert "broken" in str(failure.value.error)


@pytest.mark.asyncio
@pytest.mark.parametrize("data", [b'{} {}', b'{"choices":[]}x', b'[]'])
async def test_stream_rejects_invalid_or_multiple_objects(data: bytes):
    with pytest.raises(c.StreamReadError) as failure:
        await driver._consume_stream(httpx.Response(200, content=b"data:" + data + b"\n\ndata: [DONE]\n\n"), None)
    assert not failure.value.response_delta_seen

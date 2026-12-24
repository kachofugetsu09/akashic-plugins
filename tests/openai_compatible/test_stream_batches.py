"""真实 httpx 流上的分包、阶段和失败证据。"""
import asyncio
import json

import httpx
import pytest

from plugins.models.contract import ModelError, ModelTimeoutError, StreamCallbackError, StreamReadError
from plugins.openai_compatible.driver import _consume_stream

pytestmark = pytest.mark.asyncio
DONE = b"data: [DONE]\r\n\r\n"


def frame(**delta):
    row = json.dumps({"choices": [{"delta": delta}]}, ensure_ascii=False)
    return f"data: {row}\r\n\r\n".encode()


async def test_300_frames_preserve_first_token_order_and_count():
    pieces = [str(i) + "字" for i in range(300)]
    wire = b"".join(frame(content=piece) for piece in pieces) + DONE
    received = []

    async def observe(value):
        received.append(value)

    result = await _consume_stream(httpx.Response(200, content=wire), observe)
    assert received[0] == {"content_delta": pieces[0]}
    assert len(received) <= 3
    assert result.content == "".join(pieces) == "".join(v["content_delta"] for v in received)
    assert sum(int(v.get("output_deltas", 1)) for v in received) == 300


async def test_buffer_boundary_and_tool_switch():
    received = []

    async def observe(value):
        received.append(value)

    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self):
            wire = frame(reasoning="甲") + frame(reasoning="乙") + frame(content="答")
            split = wire.index("答".encode()) + 1
            yield wire[:split]
            assert "".join(v["thinking_delta"] for v in received) == "甲乙"
            yield wire[split:-1]
            yield wire[-1:] + frame(content="案") + frame(tool_calls=[
                {"index": 0, "id": "a", "function": {"name": "run", "arguments": "{}"}},
            ]) + frame(content="hidden")
            assert "".join(v.get("content_delta", "") for v in received) == "答案"
            yield DONE

    result = await _consume_stream(httpx.Response(200, stream=Stream()), observe)
    assert (result.thinking, result.content, result.tool_calls[0].name) == ("甲乙", "答案hidden", "run")


@pytest.mark.parametrize("observer", [False, True])
@pytest.mark.parametrize("count", [0, 3])
async def test_broken_frame_and_cancel_keep_protocol_evidence(count, observer):
    prefix = frame(content="a") * count
    seen = []

    async def observe(value):
        seen.append(value["content_delta"])

    callback = observe if observer else None
    with pytest.raises(StreamReadError) as failure:
        await _consume_stream(httpx.Response(200, content=prefix + b"data: {\n"), callback)
    assert failure.value.response_delta_seen is bool(count)
    assert "".join(seen) == ("a" * count if observer else "")

    class Abort(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield prefix
            raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError) as abort:
        await _consume_stream(httpx.Response(200, stream=Abort()), callback)
    assert getattr(abort.value, "response_delta_seen", False) is bool(count)


async def test_heartbeat_does_not_prevent_timeout():
    class Idle(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield frame(content="a") + b": ping\n\n"
            await asyncio.Event().wait()

    with pytest.raises(StreamReadError) as failure:
        await _consume_stream(httpx.Response(200, stream=Idle()), None, progress_timeout=0.02)
    assert failure.value.response_delta_seen
    assert ModelError.matches(failure.value.error, ModelTimeoutError)


async def test_callback_failure_is_not_a_transport_error():
    error = ValueError("observer failed")

    async def observe(value):
        if value["content_delta"] == "bc":
            raise error

    wire = b"".join(frame(content=c) for c in "abc") + DONE
    with pytest.raises(StreamCallbackError) as failure:
        await _consume_stream(httpx.Response(200, content=wire), observe)
    assert failure.value.error is error


async def test_split_legacy_tags():
    wire = b"".join(frame(content=c) for c in ("<th", "ink>秘密", "</think>", "答案")) + DONE
    received = []

    async def observe(value):
        received.append(value)

    result = await _consume_stream(httpx.Response(200, content=wire), observe)
    assert (result.thinking, result.content) == ("秘密", "答案")
    assert received == [{"thinking_delta": "秘密"}, {"content_delta": "答案"}]


async def test_downstream_work_does_not_use_upstream_budget(monkeypatch):
    loop = asyncio.get_running_loop()
    now = loop.time
    elapsed = 0
    monkeypatch.setattr(loop, "time", lambda: now() + elapsed)

    async def observe(value):
        nonlocal elapsed
        elapsed += 10

    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield frame(content="a") + frame(content="b")
            yield DONE

    result = await _consume_stream(httpx.Response(200, stream=Stream()), observe, progress_timeout=1)
    assert result.content == "ab"

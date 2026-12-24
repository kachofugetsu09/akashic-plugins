"""真实 Task 的预览生命周期。"""
import asyncio

import httpx
import pytest

from agent.plugin_composition.tasks import Tasks
from plugins.openai_compatible.driver import _consume_stream
from plugins.reply.status import ReplyState

pytestmark = pytest.mark.asyncio


async def test_preview_batches_and_retry():
    state = ReplyState()

    async def run(task):
        with state.open(task, "s", "test") as preview, preview("m") as delta:
            await delta({"call_record_id": "a"})
            notifications = 0
            for i in range(300):
                changed = state.changed
                await delta({"thinking_delta": str(i)})
                notifications += changed.is_set()
            assert notifications < 30
            await delta({"content_delta": "首"})
            draft = state.snapshot("s")[0].preview
            assert draft.thinking == "".join(map(str, range(300)))
            assert draft.text == "首" and draft.output_deltas == 301
            await delta({"content_delta": "尾"})
            await delta({"flush": "1"})
            assert state.snapshot("s")[0].preview.text == "首尾"
            await delta({"content_delta": "旧"})
            await delta({"retry_status": "retry"})
            await delta({"call_record_id": "b", "content_delta": "新", "first_token_ms": "2.5"})
            await delta({"content_delta": "字"})
            await asyncio.wait_for(state.changed.wait(), 1)
            draft = state.snapshot("s")[0].preview
            assert (draft.text, draft.thinking, draft.output_deltas, draft.first_token_ms) == ("新字", "", 2, 2.5)
        assert not state.snapshot("s")

    tasks = Tasks()
    task = await tasks.admit("s", lambda slot: slot.start(run))
    await task.join()
    await tasks.close()


async def test_revocation_cannot_republish_pending_text():
    state = ReplyState()
    ready = asyncio.Event()

    async def run(task):
        with state.open(task, "s", "test") as preview, preview("m") as delta:
            await delta({"content_delta": "a"})
            await delta({"content_delta": "b"})
            ready.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                with pytest.raises(asyncio.CancelledError):
                    await delta({"content_delta": "c"})
                assert state.snapshot("s")[0].preview is None
                raise

    tasks = Tasks()
    task = await tasks.admit("s", lambda slot: slot.start(run))
    await asyncio.wait_for(ready.wait(), 1)
    task.cancel()
    assert state.snapshot("s")[0].preview is None
    with pytest.raises(asyncio.CancelledError):
        await task.join()
    await tasks.close()
    state.close()


async def test_packet_batches_flushed_before_tool_wait():
    state = ReplyState()

    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self):
            for _ in range(100):
                yield b'data: {"choices":[{"delta":{"content":"x"}}]}\n\n' * 3
            yield b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"id","function":{"name":"run"}}]}}]}\n\n'
            draft = state.snapshot("s")[0].preview
            assert (draft.text, draft.output_deltas) == ("x" * 300, 300)
            yield b"data: [DONE]\n\n"

    async def run(task):
        with state.open(task, "s", "test") as preview, preview("m") as delta:
            response = await _consume_stream(httpx.Response(200, stream=Stream()), delta)
            assert response.content == "x" * 300

    tasks = Tasks()
    task = await tasks.admit("s", lambda slot: slot.start(run))
    await task.join()
    await tasks.close()


async def test_unclosed_think_tag_is_visible_when_stream_returns():
    state = ReplyState()
    wire = (
        b'data: {"choices":[{"delta":{"content":"start"}}]}\n\n'
        b'data: {"choices":[{"delta":{"content":"<think>unfinished"}}]}\n\n'
        b'data: [DONE]\n\n'
    )

    async def run(task):
        with state.open(task, "s", "test") as preview, preview("m") as delta:
            response = await _consume_stream(httpx.Response(200, content=wire), delta)
            draft = state.snapshot("s")[0].preview
            assert draft.text == response.content == "start<think>unfinished"
            assert draft.thinking == "" and draft.output_deltas == 2

    tasks = Tasks()
    try:
        task = await tasks.admit("s", lambda slot: slot.start(run))
        await task.join()
    finally:
        await tasks.close()

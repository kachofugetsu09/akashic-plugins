"""用真实账本核对新请求、恢复裁决和取消结算。"""
import asyncio
from contextlib import closing
from dataclasses import replace
from pathlib import Path
import threading
import time
from unittest.mock import AsyncMock, Mock

import pytest

from plugins.models.contract import (
    BoundModelDescriptor, CapabilitySources, DriverChatModel, LLMResponse, ModelCapabilities, ModelRequest,
)
from plugins.models.state import _BoundChat
from plugins.models.store import ModelsStore, _request_digest

BINDING = BoundModelDescriptor(
    "bind", "snap", 1, "m", "c", "openai-compatible", "1", "a", "demo", "chat", "high",
    ModelCapabilities(), CapabilitySources(), "digest",
)


@pytest.mark.asyncio
async def test_keyed_admission_recovery_and_conflicts(tmp_path: Path):
    with closing(ModelsStore(tmp_path / "models.db", tmp_path / "backup")) as store:
        store.initialize()
        driver = Mock(spec=DriverChatModel)
        driver.estimate_context_tokens.return_value = 1
        driver.complete = AsyncMock(return_value=LLMResponse("ok"))
        chat = _BoundChat(BINDING, driver, store, max_attempts=2)
        request = ModelRequest([{"role": "user", "content": "hi"}], request_key="key")
        response = await chat.complete(request)
        assert response.call_record_id and await chat.complete(request) == response
        with pytest.raises(ValueError, match="内容不一致"):
            await chat.complete(replace(request, system_prompt="changed"))
        with pytest.raises(ValueError, match="binding"):
            await _BoundChat(replace(BINDING, binding_id="other"), driver, store).complete(request)
        assert driver.complete.await_count == 1

        for key in ("orphan", "live", "budget", "backoff", "ready"):
            attempt = replace(request, request_key=key, max_retry_wait=1)
            call_id = store.resume_call(BINDING, _request_digest(attempt), request_key=key,
                                        owner_id="0:p:r:a" if key == "orphan" else "unknown", max_attempts=2)
            if key in ("budget", "backoff", "ready"):
                store.finish_call(call_id, usage=None, failure="failed",
                                  next_attempt_at=time.time() + (60 if key == "backoff" else -1))
            if key in ("orphan", "ready"):
                assert (await chat.complete(attempt)).content == "ok"
                assert [r["state"] for r in store.calls_for_key(key)] == ["error", "success"]
            else:
                expected = {"live": "owner", "budget": "预算耗尽", "backoff": "超过"}[key]
                model = _BoundChat(BINDING, driver, store) if key == "budget" else chat
                with pytest.raises(RuntimeError, match=expected):
                    await model.complete(attempt)
                assert len(store.calls_for_key(key)) == 1
        assert driver.complete.await_count == 3


@pytest.mark.asyncio
async def test_cancel_after_admission_commit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    with closing(ModelsStore(tmp_path / "models.db", tmp_path / "backup")) as store:
        store.initialize()
        driver = Mock(spec=DriverChatModel)
        chat = _BoundChat(BINDING, driver, store)
        committed, release = threading.Event(), threading.Event()
        start = store.try_start_keyed_call

        def pause(*args, **kwargs):
            result = start(*args, **kwargs)
            committed.set()
            assert release.wait(5)
            return result

        monkeypatch.setattr(store, "try_start_keyed_call", pause)
        task = asyncio.create_task(chat.complete(ModelRequest([], request_key="cancel")))
        try:
            assert await asyncio.to_thread(committed.wait, 5)
            task.cancel()
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        record, = store.calls_for_key("cancel")
        assert (record["state"], record["send_evidence"]) == ("error", "unsent")
        driver.complete.assert_not_called()


@pytest.mark.asyncio
async def test_two_stores_race_to_start_one_key(tmp_path: Path):
    path = tmp_path / "models.db"
    with closing(ModelsStore(path, tmp_path / "backup")) as first, closing(
        ModelsStore(path, tmp_path / "backup")
    ) as second:
        first.initialize()
        second.initialize()
        barrier = threading.Barrier(2, timeout=5)

        def admit(store: ModelsStore):
            barrier.wait()
            return store.try_start_keyed_call(
                BINDING, "digest", request_key="race", owner_id="owner", max_attempts=2,
            )

        results = await asyncio.gather(asyncio.to_thread(admit, first), asyncio.to_thread(admit, second))
        record, = first.calls_for_key("race")
        assert record["state"] == "started"
        assert record["id"] in results and (record,) in results

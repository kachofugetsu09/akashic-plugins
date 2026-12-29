from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from plugins.phone_use.events import PhoneEventStore
from plugins.phone_use.pipeline import (
    BUILTIN_DENOISE_ID,
    StreamPipeline,
    builtin_session_digest,
    builtin_watch_sessions,
)
from plugins.phone_use.plugin import _run_stream_worker
from plugins.phone_use.tools import PhonePipelineTool

CODE = """
def adapt(events, context):
    return [dict(source='changes', title=str(e['payload']['checked']), key=str(e['id']),
                 source_event_ids=[e['id']]) for e in events if 'checked' in e['payload']]
"""


def event(seq: int, ts: int, checked: bool | None = None) -> dict[str, Any]:
    return dict(
        event_id=str(seq),
        adapter="interaction",
        event_type="click",
        package_name="test",
        ts_ms=ts,
        payload={} if checked is None else dict(control="switch", checked=checked),
    )


@pytest.mark.asyncio
async def test_full_replay_raw_paging_and_bounds(tmp_path: Path) -> None:
    store = PhoneEventStore(tmp_path)
    pipe = StreamPipeline(tmp_path)
    tool = PhonePipelineTool(store, pipe)
    now = int(time.time() * 1000) - 2000
    store.ingest_events("d", [event(i, now, False if i == 15001 else None) for i in range(15002)])
    store.ingest_events("d", [event(15002, now + 1, True), event(15003, now - 1, True)])
    args = dict(role="adapter", output_kind="watch_event", code=CODE, raw_input=True)
    for action in ("test", "save", "dispatch_watch"):
        params = {} if action == "dispatch_watch" else args
        answer = await tool.invoke(
            "id", dict(action=action, module_id="test.change", start_ms=now, end_ms=now, **params)
        )
        data = json.loads(str(answer.parts[0].value))
        assert data["ok"], data
        report = data.get("test_report", data)
        assert report["stats"]["raw_count"] == 15002
        assert report["stats"]["output_count"] == sum(report["daily"].values()) == 1
        assert report["sample"][0]["source_event_ids"] == [15002]
        assert report["coverage"]["batches"] == 4
        assert report["coverage"]["first_ts_ms"] == report["coverage"]["last_ts_ms"] == now
    assert not await pipe.deliver_pending(store, None)


@pytest.mark.asyncio
async def test_pending_retry_filter_rebuild_and_reconnect(tmp_path: Path) -> None:
    store = PhoneEventStore(tmp_path)
    pipe = StreamPipeline(tmp_path)
    now = int(time.time() * 1000)
    store.ingest_events("d", [event(0, now, False)])
    assert pipe.save_module(
        module_id="drop", role="filter", code="def transform(events,context): return []", raw_events=[]
    )["ok"]
    assert pipe.save_module(
        module_id="changes",
        role="adapter",
        output_kind="watch_event",
        code=CODE,
        raw_input=True,
        emit_to_watch=True,
        raw_events=[],
    )["ok"]
    store.ingest_events("d", [event(1, now, False), event(2, now - 1, True)])
    attempts: list[str] = []
    received = asyncio.Event()

    async def emit(source: str, **kw: Any) -> str:
        assert source == "changes"
        attempts.append(kw["key"])
        if len(attempts) == 2:
            raise OSError("port closed")
        if kw["key"] == "4":
            received.set()
        return kw["key"]

    assert await pipe.deliver_pending(store, emit)
    pipe = StreamPipeline(tmp_path)
    assert not await pipe.deliver_pending(store, emit)
    assert attempts == ["3", "2", "3", "2"]
    assert pipe.configure_module(BUILTIN_DENOISE_ID, enabled=False)["ok"]
    pipe.materialize_streaming(store)
    assert not await pipe.deliver_pending(store, emit)
    assert len(attempts) == 4
    store.ingest_events("d", [event(3, now, True)])
    wake, disconnected = asyncio.Event(), asyncio.Event()

    def port() -> Any:
        if not disconnected.is_set():
            disconnected.set()
            return None
        return emit

    worker = asyncio.create_task(_run_stream_worker(MagicMock(), store, pipe, wake, port))
    try:
        await asyncio.wait_for(disconnected.wait(), 2)
        wake.set()
        await asyncio.wait_for(received.wait(), 5)
        assert attempts[-1] == "4"
    finally:
        worker.cancel()
        with pytest.raises(asyncio.CancelledError):
            await worker


def test_digest_preserves_post_action_delta(tmp_path: Path) -> None:
    store = PhoneEventStore(tmp_path)
    now = int(time.time() * 1000)
    store.ingest_events(
        "d",
        [
            event(1, now, True),
            event(2, now + 1, False),
            dict(
                event(3, now + 2),
                event_type="context",
                payload=dict(added_texts=[f"页面长文本内容{i}" for i in range(30)] + ["已停用"]),
            ),
        ],
    )
    raw = store.query_stream_events()
    digest = builtin_session_digest(raw, {})[0]
    assert [change["checked"] for change in digest["state_changes"]] == [True, False]
    assert digest["added_texts"][-1] == "已停用"
    text = builtin_watch_sessions(raw, {})[0]["text"]
    assert "checked=False" in text and "已停用" in text


@pytest.mark.asyncio
async def test_opt_in_reactivation_and_late_batch_failure(tmp_path: Path) -> None:
    store = PhoneEventStore(tmp_path)
    pipe = StreamPipeline(tmp_path)
    tool = PhonePipelineTool(store, pipe)
    now = int(time.time() * 1000) - 1000
    store.ingest_events("d", [event(1, now, True), event(2, now, False)])
    code = CODE.replace(
        "    return", "    if any(e['id'] == 2 for e in events): raise ValueError('bad batch')\n    return"
    )
    result = await tool.invoke(
        "id",
        dict(action="save", module_id="draft", role="adapter", output_kind="watch_event", batch_size=1, code=code),
    )
    failed = json.loads(str(result.parts[0].value))
    assert not failed["ok"] and failed["batch"] == 2
    assert pipe.get_module("draft") is None

    assert pipe.save_module(
        module_id="draft", role="adapter", output_kind="watch_event", code=CODE, raw_input=True, raw_events=[]
    )["ok"]
    received: list[str] = []

    async def emit(source: str, **kw: Any) -> str:
        received.append(kw["key"])
        return kw["key"]

    assert not await pipe.deliver_pending(store, emit)
    assert not received
    assert pipe.configure_module("draft", emit_to_watch=True)["ok"]
    store.ingest_events("d", [event(3, now, True)])
    assert not await pipe.deliver_pending(store, emit)
    assert received == ["3"]
    assert pipe.configure_module("draft", emit_to_watch=False)["ok"]
    store.ingest_events("d", [event(4, now, False)])
    assert pipe.configure_module("draft", emit_to_watch=True)["ok"]
    store.ingest_events("d", [event(5, now, True)])
    assert not await pipe.deliver_pending(store, emit)
    assert received == ["3", "5"]

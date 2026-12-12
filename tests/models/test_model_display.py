"""models 消息展示：MODEL_DISPLAY 提供 ThinkingDisplay，投影不暴露 continuation。"""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from pathlib import Path

import pytest

from agent.plugin_composition import CompositionRoot, Context, FiberState, PluginRuntime
from plugins.ledger.contract import ContentPart, Message, MessagePage, Output
from plugins.models.projection import MODEL_DISPLAY, display_facts
from plugins.ui.contract import ThinkingDisplay
from plugins.ui.message_display import project_message_rows


def test_display_facts_returns_thinking_display_without_continuation() -> None:
    part = ContentPart(
        kind="model.facts",
        value={
            "call_record_id": "call-1",
            "tool_ids": {},
            "thinking": "step by step",
            "continuation": {"binding_id": "b1", "payload": {"secret": "token"}},
        },
    )
    shown = display_facts(part)
    assert shown == ThinkingDisplay("step by step", {"call_record_id": "call-1", "thinking": "step by step"})


@pytest.mark.asyncio
async def test_model_display_service_projects_thinking_row(tmp_path: Path) -> None:
    root = CompositionRoot("model-display-test")

    async def provide_display(ctx: Context) -> None:
        _ = await ctx.provide(MODEL_DISPLAY, display_facts)

    async def read_rows(ctx: Context) -> list[dict[str, object]]:
        part = ContentPart(
            kind="model.facts",
            value={
                "call_record_id": "call-2",
                "tool_ids": {},
                "thinking": "internal trace",
                "continuation": {"binding_id": "b1", "payload": {"opaque": True}},
            },
        )
        msg = Message(
            message_id="m1",
            session_id="s1",
            seq=0,
            recorded_at=datetime(2026, 12, 12, tzinfo=timezone.utc),
            author="assistant",
            source="test",
            body=Output(parts=(part,), finish="complete"),
        )
        page = MessagePage(messages=(msg,), attachments={"m1": ()}, bindings={}, through_seq=0, has_more=False)
        return await project_message_rows(ctx, page, display_only=True)

    rows: list[dict[str, object]] = []
    try:
        provider_fiber = await root.mount(
            provide_display,
            name="models",
            runtime=PluginRuntime("models", "test", tmp_path, tmp_path, tmp_path, {}),
        )
        assert provider_fiber.state is FiberState.ACTIVE, provider_fiber.error
        consumer_fiber = await root.mount(
            lambda ctx: _collect(ctx, rows, read_rows),
            name="ui",
            runtime=PluginRuntime("ui", "test", tmp_path, tmp_path, tmp_path, {}),
        )
        assert consumer_fiber.state is FiberState.ACTIVE, consumer_fiber.error
    finally:
        await root.dispose()

    assert len(rows) == 1
    body = rows[0]["body"]
    assert isinstance(body, dict)
    parts = body["parts"]
    assert isinstance(parts, list) and len(parts) == 1
    assert parts[0] == {
        "kind": "model.facts",
        "display": "thinking",
        "text": "internal trace",
        "value": {"call_record_id": "call-2", "thinking": "internal trace"},
    }


async def _collect(
    ctx: Context,
    out: list[dict[str, object]],
    fn: Callable[[Context], Awaitable[list[dict[str, object]]]],
) -> None:
    out.extend(await fn(ctx))

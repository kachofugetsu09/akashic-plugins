"""工具续接、回合结束和跨来源重放使用同一套附件归属规则。"""
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from plugins.context.api import check_summary
from plugins.ledger.contract import CallRef, ContentPart, Control, Input, Message, Output, ToolCall, ToolResult
from plugins.models.content import render_content
from plugins.models.contract import RenderedContent
from plugins.models.projection import MessageProjection


_IMAGE = {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}}
_REF = ContentPart("artifact_ref", "shared")
_TEXT = ContentPart("text", "继续")
_AGY = "agy-tui/gemini-4-hydrogen"


def _message(seq: int, body: Any, source: str = "chat") -> Message:
    return Message(str(seq), "session", seq, datetime.now(UTC), "test", source, body)


def _projection(model_name: str = _AGY) -> MessageProjection:
    model: Any = SimpleNamespace(descriptor=SimpleNamespace(
        binding_id="binding", driver_id="openai-compatible", model=model_name,
        capabilities=SimpleNamespace(context_window=10000),
    ))

    def transform(message: Message, index: int) -> RenderedContent | None:
        if isinstance(message.body, ToolResult) and message.body.parts[index] == _REF:
            return RenderedContent(({"type": "text", "text": "img-handle"}, _IMAGE), complete=True)
        return None

    return MessageProjection(
        model, source="chat", tool_name=str, check_summary=check_summary,
        read_call=lambda _: {"state": "success", "binding": {"binding_id": "binding"}},
        render_content=lambda part: render_content(part, artifacts={"shared": (_IMAGE,)}),
        prepare_content=lambda *_: transform, dynamic_content_kinds=frozenset({"artifact_ref"}),
    )


def _images(rows):
    return [row["role"] for row in rows for block in row["content"] if block == _IMAGE]


@pytest.mark.parametrize("close", [Output((_TEXT,), "complete"), Output((), "quiet"), Control("abandon", 6)])
def test_tool_pixels_last_until_calling_turn_closes(close):
    projection = _projection()
    history = (
        _message(0, Input((_TEXT,))),
        _message(1, Output((ToolCall("read", {}),), "continue")),
        _message(2, ToolResult(CallRef("1", 0), "success", (_REF,))),
        _message(3, Input((_TEXT,))),
        _message(4, Output((_TEXT,), "complete"), "other"),
        _message(5, Output((ToolCall("read", {}),), "continue")),
        _message(6, ToolResult(CallRef("5", 0), "success", (_REF,))),
    )
    first = projection.render(history[:3], after_seq=-1)
    second = projection.render(history, after_seq=-1)
    assert second.messages[:len(first.messages)] == first.messages
    assert _images(second.messages) == ["tool", "tool"]
    assert ("2", 0) in second.content_refs

    closed = (*history, _message(7, close), _message(8, Input((_TEXT,))))
    replay = projection.render(closed, after_seq=-1)
    assert replay.messages == _projection().render(closed, after_seq=-1).messages
    assert not _images(replay.messages)
    assert "img-handle" in str(replay.messages)
    assert ("2", 0) not in replay.content_refs


@pytest.mark.parametrize("name,expected", [(_AGY, ["user"]), ("other/vision", ["tool", "user", "user"])])
def test_shared_picture_is_filtered_by_occurrence_only_on_agy(name, expected):
    rows = _projection(name).render((
        _message(0, Output((ToolCall("read", {}),), "continue"), "other"),
        _message(1, ToolResult(CallRef("0", 0), "success", (_REF,)), "other"),
        _message(2, Output((_TEXT, _REF), "complete"), "other"),
        _message(3, Input((_REF,))),
    ), after_seq=-1).messages
    assert _images(rows) == expected
    assert rows[-1]["content"] == (_IMAGE,)


def test_meme_keeps_wire_reply_and_only_the_original_user_upload():
    facts = ContentPart("model.facts", {
        "call_record_id": "call", "tool_ids": {}, "thinking": None,
        "continuation": None, "wire_content": "<meme:awkward>",
    })
    rows = _projection().render((
        _message(0, Input((_REF,))),
        _message(1, Output((_REF, facts), "complete")),
        _message(2, Input((_TEXT,))),
    ), after_seq=-1).messages
    assert _images(rows[:1]) == ["user"]
    assert rows[1] == {"role": "assistant", "content": ({"type": "text", "text": "<meme:awkward>"},)}
    assert not _images(rows[2:])

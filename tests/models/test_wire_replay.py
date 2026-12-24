"""回放原文只影响当前助手正文，不覆盖工具结果、附件和拒绝占位。"""
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

from plugins.context.api import check_summary
from plugins.ledger.contract import CallRef, ContentPart, Control, Message, Output, ToolCall, ToolResult
from plugins.models.content import render_content
from plugins.models.contract import CONTENT_REJECTED_FAILURE, RenderedContent
from plugins.models.projection import MessageProjection


def _message(seq: int, body: Any) -> Message:
    return Message(str(seq), "session", seq, datetime.now(UTC), "test", "conversation", body)


def _render(*tail: Message, transform_text: bool = False) -> str:
    """同一工具请求包含协议正文和独立附件，动态转换可只命中工具结果。"""
    model: Any = SimpleNamespace(descriptor=SimpleNamespace(
        binding_id="model", capabilities=SimpleNamespace(context_window=10000),
    ))
    facts = ContentPart("model.facts", {
        "call_record_id": "call", "tool_ids": {"2": "remote"}, "thinking": None,
        "continuation": None, "wire_content": "hello<cue:warm>",
    })
    output = _message(0, Output((
        ContentPart("text", "hello"), ContentPart("artifact_ref", "file"), ToolCall("tool", {}), facts,
    ), "continue"))

    def transform(message: Message, index: int) -> RenderedContent | None:
        if isinstance(message.body, ToolResult) or (transform_text and index == 0):
            return RenderedContent(({"type": "text", "text": "preview"},))
        return None

    projection = MessageProjection(
        model, source="conversation", tool_name=lambda _: "example",
        read_call=lambda _: {"state": "success", "binding": {"binding_id": "model"}},
        check_summary=check_summary, prepare_content=lambda *_: transform,
        render_content=lambda part: render_content(part, artifacts={"file": ({"type": "text", "text": "attachment"},)}),
    )
    return str(projection.render((output, *tail), after_seq=-1).messages)


def test_transformed_result_keeps_wire_text_and_attachment() -> None:
    result = _message(1, ToolResult(CallRef("0", 2), "success", (ContentPart("text", "full"),)))
    rows = _render(result)
    assert "hello<cue:warm>" in rows and "preview" in rows and "attachment" in rows
    assert "hello" not in _render(result, transform_text=True)


def test_abandoned_tool_status_and_rejection_survive_replay() -> None:
    abandon = _message(2, Control("abandon", 0))
    assert "外部效果未结算" in _render(abandon)
    rejected = _render(_message(1, Control("failure", 0, CONTENT_REJECTED_FAILURE)), abandon)
    assert "hello" not in rejected and "attachment" not in rejected

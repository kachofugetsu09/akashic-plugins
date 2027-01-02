"""跨来源唤醒时，摘要覆盖按会话核对，原文按来源可见性投影。"""
from datetime import UTC, datetime
from typing import NamedTuple
from unittest.mock import Mock

import pytest

from plugins.compaction.plugin import _visible_messages
from plugins.context.api import Materials, Summary, material_data
from plugins.context.contract import SummaryCoverage
from plugins.context.plugin import ContextBuilder
from plugins.ledger.contract import (
    CallRef, ContentPart, HistoryWindow, Input, Message, MessageSnapshot, Output, ToolCall, ToolResult,
)
from plugins.models.contract import ModelRequest
from plugins.models.projection import MessageProjection
from plugins.reply_program.program import RequestHistory, _clamp_window, visible_messages


class _Prefix(NamedTuple):
    messages: tuple[Message, ...]
    session_id: str
    revision: int


def _history() -> tuple[Message, ...]:
    # 旧任务只完成了工具调用，没有最终 Output。后半段仍是摘要空洞。
    def message(seq, body, source="job:old"):
        return Message(f"m{seq}", "session", seq, datetime.now(UTC), "app", source, body, {})

    def pair(seq):
        return (
            message(seq, Output((ToolCall("tool", {}),), "continue")),
            message(seq + 1, ToolResult(CallRef(f"m{seq}", 0), "success", (ContentPart("text", "result"),))),
        )

    return (
        *pair(0), *pair(2),
        message(4, Input((ContentPart("text", "question"),)), "conversation"),
        message(5, Output((ContentPart("text", "answer"),), "complete"), "conversation"),
    )


def _options(coverage):
    model = Mock(context_window=None, max_tool_schemas=None)
    model.render.return_value = ModelRequest(messages=())
    model.estimate.return_value = 10
    summary = Summary("ref", coverage, "checkpoint") if coverage else None
    return dict(materials=material_data(Materials("sys", summary=summary)), model=model, max_output_tokens=100)


@pytest.mark.parametrize("source", ["job:new", "subagent:child", "conversation"])
def test_wake_with_partially_covered_unfinished_job(source):
    rows = _history()
    reader = Mock()
    if source != "conversation":
        assert _clamp_window(reader, source, HistoryWindow(1, 1), 5, -1) == HistoryWindow(1, 1)
    coverage = SummaryCoverage(4, "m4", 3, (2, 3))
    options = _options(coverage)
    history = RequestHistory(ContextBuilder(), source, own=False)
    request, error = history.build_attempt(rows, **options)
    assert error is None
    assert "conversation-checkpoint" in request.messages[1]["content"]
    rendered = options["model"].render.call_args
    assert rendered.args[0] == rows[:2] + rows[4:]
    assert rendered.kwargs["covered_message_ids"] == {"m0", "m1", "m4"}
    assert _visible_messages(rows, source, coverage) == rendered.args[0]
    assert visible_messages(rows, source) == rows[4:]


def test_hidden_anchor_and_real_window():
    rows = _history()
    history = RequestHistory(ContextBuilder(), "job:new", own=False)
    options = _options(SummaryCoverage(1, "m1", 2))
    history.build(rows, **options)
    assert options["model"].render.call_args.args[0] == rows[:2] + rows[4:]
    prefix = _Prefix(messages=rows, session_id="session", revision=1)
    history.build(MessageSnapshot(prefix, 6, 5, 1, 2), **options)
    assert options["model"].render.call_args.args[0] == rows[4:]
    with pytest.raises(ValueError, match="窗口读面省略"):
        history.build(MessageSnapshot(prefix, 6, 5, 2, 3), **options)


@pytest.mark.parametrize(("coverage", "reason"), [
    (SummaryCoverage(1, "missing", 2), "摘要覆盖与实际消息不一致"),
    (SummaryCoverage(1, "m1", 1), "摘要覆盖与实际消息不一致"),
    (SummaryCoverage(1, "m0", 2), "摘要覆盖边界"),
    (SummaryCoverage(0, "m0", 1), "不能切开工具调用"),
    (SummaryCoverage(1, "m1", 1, (0,)), "不能切开工具调用"),
])
def test_hidden_segment_cannot_mask_invalid_summary(coverage, reason):
    history = RequestHistory(ContextBuilder(), "job:new", own=False)
    with pytest.raises(ValueError, match=reason):
        history.build_attempt(_history(), **_options(coverage))


def test_unresolved_hidden_call_cannot_be_summarized():
    history = RequestHistory(ContextBuilder(), "job:new", own=False)
    with pytest.raises(ValueError, match="尚未结算"):
        history.build(_history()[:1], **_options(SummaryCoverage(0, "m0", 1)))


def test_real_projection_emits_only_checkpoint_for_unfinished_job():
    history = RequestHistory(ContextBuilder(), "job:new", own=False)
    model = Mock(max_tool_schemas=None)
    model.descriptor.capabilities.context_window = None
    model.estimate_context_tokens.return_value = 10
    options = _options(SummaryCoverage(1, "m1", 2))
    projection = MessageProjection(
        model, source="job:new", render_content=Mock(), tool_name=Mock(),
        read_call=lambda ref: {}, check_summary=history.check_summary,
    )
    request = history.build(_history()[:4], **{**options, "model": projection})
    assert [row["role"] for row in request.messages] == ["system", "user"]
    assert "conversation-checkpoint" in request.messages[1]["content"]
    assert "result" not in str(request.messages)


def test_own_history_stays_isolated_without_summary():
    rows = _history()
    options = _options(None)
    RequestHistory(ContextBuilder(), "job:old", own=True).build(rows, **options)
    assert options["model"].render.call_args.args[0] == rows[:4]


def test_window_preserves_unfinished_source_and_latest_input():
    reader = Mock()
    covered = HistoryWindow(20, 3)
    reader.latest_finished_output_seq.return_value = None
    reader.latest_input_seq.return_value = None
    # 已有工具调用但没有 Input 或终态的旧来源，仍需要完整的结算历史。
    assert _clamp_window(reader, "job:old", covered, 30, 2) is None
    reader.latest_finished_output_seq.return_value = 18
    reader.latest_input_seq.return_value = 12
    reader.scan_controls.return_value = False
    assert _clamp_window(reader, "conversation", covered, 30, 25) == HistoryWindow(11, 3)
    reader.scan_controls.return_value = True
    assert _clamp_window(reader, "conversation", covered, 30, 25) is None


def test_new_source_keeps_session_anchor_when_summary_reaches_head():
    assert _clamp_window(Mock(), "job:new", HistoryWindow(20, 3), 20, -1) == HistoryWindow(19, 3)

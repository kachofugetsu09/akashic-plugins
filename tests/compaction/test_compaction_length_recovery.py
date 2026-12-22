"""测试摘要生成触及 finish_reason='length' 时的有界扩容与紧凑目标恢复。"""
from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from plugins.compaction.message_summary import (
    BLOCKING_SUMMARY,
    OPTIONAL_SUMMARY,
    SummaryError,
    summarize,
)
from plugins.ledger.contract import ContentPart, Input, Message
from plugins.models.contract import (
    ContextLengthError,
    LLMResponse,
    ModelRequest,
    ToolCall as ModelToolCall,
    estimate_tokens,
)

VALID_SUMMARY = (
    "## Goal\n- 修复长对话摘要截断\n\n"
    "## Constraints & Preferences\n- 保持首次请求预算不变\n\n"
    "## Key Decisions\n- 仅在 length 后有界扩容\n\n"
    "## Progress\n### Done\n- 完成复现\n### In Progress\n- 补充回归测试\n### Blocked\n- (none)\n\n"
    "## Next Steps\n1. 提交 PR\n\n"
    "## Relevant Files\n- `plugins/compaction/message_summary.py`: 摘要生成与恢复\n\n"
    "## Critical Context\n- 默认上限 8192\n"
)


def _msg(seq: int, text: str) -> Message:
    return Message(
        f"m-{seq}",
        "akashic:test",
        seq,
        datetime(2026, 12, 22, tzinfo=UTC),
        "user",
        "conversation",
        Input((ContentPart("text", text),)),
        {},
    )


class _FakeModel:
    def __init__(
        self,
        replies: list[LLMResponse | Exception],
        *,
        window: int = 64_000,
        max_output: int = 32_768,
        model_id: str = "fake-reasoning-model",
    ):
        self._replies = list(replies)
        self.requests: list[ModelRequest] = []
        self.descriptor = SimpleNamespace(
            model_id=model_id,
            binding_id=f"binding:{model_id}",
            capabilities=SimpleNamespace(context_window=window, max_output_tokens=max_output),
        )

    def estimate_context_tokens(self, messages: Any, tools: Any = ()) -> int:
        return estimate_tokens(messages, tools, chars_per_token=3)

    async def complete(self, request: ModelRequest) -> LLMResponse:
        self.requests.append(request)
        item = self._replies.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


@pytest.mark.asyncio
async def test_length_expands_output_headroom_without_changing_prompt_or_omitting_groups() -> None:
    groups = ((_msg(1, "第一轮上下文"),), (_msg(2, "第二轮上下文"),))
    model = _FakeModel([
        LLMResponse(content=VALID_SUMMARY, finish_reason="length", call_record_id="call-1"),
        LLMResponse(content=VALID_SUMMARY, finish_reason="stop", call_record_id="call-2"),
    ])

    text, calls, selected = await summarize(
        groups, previous="", limit=8192, model=model, fallback=model, call=BLOCKING_SUMMARY,
    )

    assert text == VALID_SUMMARY.strip()
    assert calls == ("call-2",)
    assert selected == groups
    assert len(model.requests) == 2
    assert model.requests[0].max_output_tokens == 16384
    assert model.requests[1].max_output_tokens == 32768
    assert model.requests[0].messages == model.requests[1].messages


@pytest.mark.asyncio
async def test_length_with_empty_content_recovers_on_expanded_retry() -> None:
    groups = ((_msg(1, "隐藏 reasoning 吃光默认预算"),),)
    model = _FakeModel([
        LLMResponse(content="", finish_reason="length", call_record_id="call-1"),
        LLMResponse(content=VALID_SUMMARY, finish_reason="stop", call_record_id="call-2"),
    ])

    text, calls, _ = await summarize(
        groups, previous="", limit=8192, model=model, fallback=model, call=BLOCKING_SUMMARY,
    )

    assert text == VALID_SUMMARY.strip()
    assert calls == ("call-2",)
    assert [req.max_output_tokens for req in model.requests] == [16384, 32768]


@pytest.mark.asyncio
async def test_length_falls_back_to_compact_target_when_model_caps_output_at_8192() -> None:
    groups = ((_msg(1, "输出上限锁死在 8192"),),)
    model = _FakeModel(
        [
            LLMResponse(content=VALID_SUMMARY, finish_reason="length", call_record_id="call-1"),
            LLMResponse(content=VALID_SUMMARY, finish_reason="stop", call_record_id="call-2"),
        ],
        max_output=8192,
    )

    text, calls, _ = await summarize(
        groups, previous="", limit=8192, model=model, fallback=model, call=BLOCKING_SUMMARY,
    )

    assert text == VALID_SUMMARY.strip()
    assert calls == ("call-2",)
    assert [req.max_output_tokens for req in model.requests] == [8192, 8192]
    assert "约 4,096 tokens" in model.requests[0].messages[1]["content"]
    assert "约 2,048 tokens" in model.requests[1].messages[1]["content"]
    assert "极度精炼以防截断" in model.requests[1].messages[1]["content"]


@pytest.mark.asyncio
async def test_length_exhausts_bounded_retries_and_never_publishes_truncated_summary() -> None:
    groups = ((_msg(1, "持续截断"),),)
    model = _FakeModel([
        LLMResponse(content=VALID_SUMMARY, finish_reason="length", call_record_id="call-1"),
        LLMResponse(content=VALID_SUMMARY, finish_reason="length", call_record_id="call-2"),
        LLMResponse(content=VALID_SUMMARY, finish_reason="length", call_record_id="call-3"),
    ])

    with pytest.raises(SummaryError, match="length"):
        await summarize(
            groups, previous="", limit=8192, model=model, fallback=model, call=BLOCKING_SUMMARY,
        )

    assert len(model.requests) == 3
    assert [req.max_output_tokens for req in model.requests] == [16384, 32768, 32768]
    assert "约 2,048 tokens" in model.requests[2].messages[1]["content"]


@pytest.mark.asyncio
async def test_nudge_truncated_by_length_shares_bounded_recovery() -> None:
    groups = ((_msg(1, "先误调工具再截断"),),)
    model = _FakeModel([
        LLMResponse(
            content="",
            finish_reason="tool_calls",
            tool_calls=[ModelToolCall(id="tc-1", name="shell", arguments={"cmd": "ls"})],
            call_record_id="call-1",
        ),
        LLMResponse(content=VALID_SUMMARY, finish_reason="length", call_record_id="call-2"),
        LLMResponse(content=VALID_SUMMARY, finish_reason="stop", call_record_id="call-3"),
    ])

    text, calls, _ = await summarize(
        groups, previous="", limit=8192, model=model, fallback=model, call=BLOCKING_SUMMARY,
    )

    assert text == VALID_SUMMARY.strip()
    assert calls == ("call-3",)
    assert [req.max_output_tokens for req in model.requests] == [16384, 16384, 32768]


@pytest.mark.asyncio
async def test_optional_summary_recovers_once_from_length_and_stops_bounded() -> None:
    groups = ((_msg(1, "软水位可选压缩"),),)
    model = _FakeModel([
        LLMResponse(content=VALID_SUMMARY, finish_reason="length", call_record_id="call-1"),
        LLMResponse(content=VALID_SUMMARY, finish_reason="stop", call_record_id="call-2"),
    ])

    text, calls, _ = await summarize(
        groups, previous="", limit=8192, model=model, fallback=model, call=OPTIONAL_SUMMARY,
    )
    assert text == VALID_SUMMARY.strip()
    assert calls == ("call-2",)
    assert [req.max_output_tokens for req in model.requests] == [16384, 32768]
    assert all(req.max_attempts == 1 for req in model.requests)

    # 连续两次 length 仍受 length_retries=1 上限约束，绝不发布截断摘要
    model_fail = _FakeModel([
        LLMResponse(content=VALID_SUMMARY, finish_reason="length", call_record_id="call-1"),
        LLMResponse(content=VALID_SUMMARY, finish_reason="length", call_record_id="call-2"),
    ])
    with pytest.raises(SummaryError, match="length"):
        await summarize(
            groups, previous="", limit=8192, model=model_fail, fallback=model_fail, call=OPTIONAL_SUMMARY,
        )
    assert len(model_fail.requests) == 2


@pytest.mark.asyncio
async def test_length_then_context_length_error_preserves_shrink_recovery() -> None:
    groups = ((_msg(1, "A " * 500),), (_msg(2, "B " * 500),))
    model = _FakeModel([
        LLMResponse(content="", finish_reason="length", call_record_id="call-1"),
        ContextLengthError("too long").exception(),
        LLMResponse(content=VALID_SUMMARY, finish_reason="stop", call_record_id="call-3"),
    ])

    text, calls, _ = await summarize(
        groups, previous="", limit=8192, model=model, fallback=model, call=BLOCKING_SUMMARY,
    )

    assert text == VALID_SUMMARY.strip()
    assert calls == ("call-3",)
    assert len(model.requests) == 3

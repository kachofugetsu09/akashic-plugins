"""用真实对话、工具和材料装配验证发到模型的消息序列。"""
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path

import pytest

from plugins.channels.contract import CHANNEL_INPUT_V2 as CHANNEL_INPUT, ChannelInboundMessage
from tests.test_background_jobs import _finished, _job_sources, _rows_until, _send
from tests.test_default_reply import application, live_root


def _with_reminders(root: Path) -> None:
    """让同一输入在工具完成后收到新提醒，下一轮再更新实时环境。"""
    _job_sources(root)
    owner = root / "step_material"
    owner.mkdir()
    (owner / "plugin.py").write_text('''
from plugins.context.contract import MATERIALS_V4
from plugins.ledger.contract import Input, ToolResult

api_version = 3
name = "step_material"
version = "1.0.0"
inject = (MATERIALS_V4,)

async def apply(ctx):
    async def prepare(snapshot, source):
        done = any(isinstance(m.body, ToolResult) for m in snapshot)
        inputs = sum(isinstance(m.body, Input) for m in snapshot)
        return {"reminders": (
            {"name": "step", "text": "step-after" if done else "step-before", "priority": 10},
            {"name": "live", "text": "live-new" if inputs >= 3 else "live-old", "priority": 20, "replay": False},
        )}
    await ctx.require(MATERIALS_V4).register(ctx, name="step-material", kind="context", prepare=prepare)
''')


@pytest.mark.asyncio
async def test_new_input_keeps_previous_prompt(tmp_path: Path) -> None:
    """结束上一轮再发送输入，原请求在尾部实时上下文之外需完整保留在上次回复之前。"""
    async with application(tmp_path, replying=True, shell=True, extra_sources=_job_sources) as (log, host):
        calls, _ = await _send(host)
        await _rows_until(log, lambda rows: _finished(rows, 1))
        async with live_root(host) as root:
            await root.context.require(CHANNEL_INPUT)("test:room", "u2", ChannelInboundMessage(
                "test", "user", "room", "follow up", datetime(2026, 10, 11, tzinfo=UTC), {},
            ))
        await _rows_until(log, lambda rows: _finished(rows, 2))
        previous, current = calls[-2].messages, calls[-1].messages
        assert current[0] == previous[0]
        assert current[1]["content"] == previous[1]["content"][:-1]
        assert current[len(previous)]["role"] == "assistant"
        assert "follow up" in str(current[len(previous) + 1:])
        assert str(current).count("默认命令 shell") == 1


@pytest.mark.asyncio
async def test_changed_reminder_extends_prompt_without_freezing_live_context(tmp_path: Path) -> None:
    """变化的可回放提醒随工具结果追加，实时材料附在末尾且变化不改写前缀。"""
    async with application(tmp_path, replying=True, shell=True, extra_sources=_with_reminders) as (log, host):
        calls, _ = await _send(host)
        before = tuple(await _rows_until(log, lambda rows: _finished(rows, 1)))
        first, second = (call.messages for call in calls)
        assert second[:len(first) - 1] == first[:-1]
        tail = second[len(first):]
        assert [row["role"] for row in tail] == ["assistant", "tool", "user"]
        assert "step-after" in tail[-1]["content"]
        assert "live-old" in tail[-1]["content"]
        assert "step-before" in str(first)
        for i in (2, 3):
            async with live_root(host) as root:
                await root.context.require(CHANNEL_INPUT)("test:room", f"u{i}", ChannelInboundMessage(
                    "test", "user", "room", f"next {i}", datetime(2026, 10, 11, tzinfo=UTC), {},
                ))
            await _rows_until(log, lambda rows: _finished(rows, i))
        prev, curr = calls[-2].messages, calls[-1].messages
        assert "live-old" in str(prev)
        assert "live-old" not in str(curr)
        assert curr[:len(prev) - 1] == prev[:-1]
        assert sum(row["role"] == "user" and "live-new" in str(row["content"]) for row in curr) == 1
        assert "live-new" in str(curr[-1]["content"])
        after = tuple(log.reader("test:room").snapshot())
        assert after[:len(before)] == before
        assert "live-old" not in str(after) and "live-new" not in str(after)


def _with_protocols(root: Path) -> None:
    """让模型在工具调用和最终回复中分别使用协议和普通正文。"""
    _job_sources(root)
    owner = root / "tags"
    owner.mkdir()
    (owner / "plugin.py").write_text(r'''
import re
from plugins.content.plugin import CONTENT

api_version = 3
name = "tags"
version = "1.0.0"
inject = (CONTENT,)

async def apply(ctx):
    async def decode(source, references):
        matches = list(source.matches(re.compile(r"<(?:cue:warm|meme:happy)>")))
        return [dict(start=m.start(), end=m.end(), parts=()) for m in matches], {"tags": [m[0] for m in matches]}
    await ctx.require(CONTENT).register(ctx, dict(
        name="tags", prompt="标记", decode=decode, content={},
    ))
''')
    provider = root / "test_provider/plugin.py"
    provider.write_text(provider.read_text().replace(
        "LLMResponse(None, [ToolCall", 'LLMResponse("你好<cue:warm>！<meme:happy>", [ToolCall',
    ))


@pytest.mark.asyncio
async def test_protocol_wire_replay(tmp_path: Path) -> None:
    """工具后及下一轮都重放原文，消息读面保留干净正文和独立标记。"""
    from plugins.ledger.contract import ContentPart, Output

    async with application(tmp_path, replying=True, shell=True, extra_sources=_with_protocols) as (log, host):
        calls, _ = await _send(host)
        before = tuple(await _rows_until(log, lambda rows: _finished(rows, 1)))
        outputs = [row for row in before if isinstance(row.body, Output)]
        tagged, _ = outputs
        texts = [p.value for p in tagged.body.parts if isinstance(p, ContentPart) and p.kind == "text"]
        assert texts == ["你好", "！"]
        assert list(tagged.metadata["tags"]["tags"]) == ["<cue:warm>", "<meme:happy>"]
        facts = [p.value for row in outputs for p in row.body.parts
                 if isinstance(p, ContentPart) and p.kind == "model.facts"]
        assert isinstance(facts[1], Mapping)
        assert "wire_content" not in facts[1]
        async with live_root(host) as root:
            await root.context.require(CHANNEL_INPUT)("test:room", "u2", ChannelInboundMessage(
                "test", "user", "room", "next", datetime(2026, 10, 11, tzinfo=UTC), {},
            ))
        await _rows_until(log, lambda rows: _finished(rows, 2))
        assert tuple(log.reader("test:room").snapshot())[:len(before)] == before
        for request in calls[1:]:
            reply = next(row for row in request.messages if row["role"] == "assistant")
            assert reply["tool_calls"][0]["id"] == "provider-call"
            assert [b["text"] for b in reply["content"]] == ["你好<cue:warm>！<meme:happy>"]


@pytest.mark.asyncio
async def test_live_reminder_cannot_survive_in_opaque_session(tmp_path: Path) -> None:
    """材料出现及撤回时都不接入旧状态，之后的稳定轮次恢复续接。"""
    def sources(root: Path) -> None:
        _with_reminders(root)
        material = root / "step_material/plugin.py"
        material.write_text(material.read_text().replace(
            '"live-new" if inputs >= 3 else "live-old"', '"live" if inputs == 2 else ""',
        ))
        provider = root / "test_provider/plugin.py"
        provider.write_text("from plugins.models.contract import ModelContinuation\n" + provider.read_text().replace(
            'LLMResponse("finished")',
            'LLMResponse("finished", continuation=ModelContinuation("fixture-model", {"step": len(calls)}))',
        ))

    async with application(tmp_path, replying=True, extra_sources=sources) as (log, host):
        calls, _ = await _send(host)
        await _rows_until(log, lambda rows: _finished(rows, 1))
        for i in (2, 3, 4):
            async with live_root(host) as root:
                await root.context.require(CHANNEL_INPUT)("test:room", f"u{i}", ChannelInboundMessage(
                    "test", "user", "room", f"next {i}", datetime(2026, 10, 11, tzinfo=UTC), {},
                ))
            await _rows_until(log, lambda rows: _finished(rows, i))
        live, removed, stable = calls[-3:]
        assert "live" in str(live.messages[-1]["content"])
        assert live.continuation is None
        assert removed.continuation is None
        assert stable.continuation.payload["step"] == len(calls) - 1

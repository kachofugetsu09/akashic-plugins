"""用真实对话、工具和材料装配验证发到模型的消息序列。"""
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

"""后台任务经真实回复循环调用工具时，已发给模型的前缀应保持稳定。"""
from pathlib import Path

import pytest

from tests.test_background_jobs import _abandoning_wake_sources, _finished, _rows_until, _send
from tests.test_default_reply import application


@pytest.mark.asyncio
async def test_background_tool_steps_keep_the_prompt_prefix(tmp_path: Path) -> None:
    """普通回合结束后唤醒后台任务，跨两次工具调用检查实际模型请求。"""
    async with application(tmp_path, replying=True, shell=True, max_steps=4,
                           extra_sources=_abandoning_wake_sources) as (log, host):
        calls, gate = await _send(host)
        before = tuple(await _rows_until(log, lambda rows: _finished(rows, 1)))
        gate.set()
        after = tuple(await _rows_until(log, lambda rows: _finished(rows, 2)))
        assert after[:len(before)] == before
        assert len(calls) == 5
        first, second, third = (call.messages for call in calls[2:])
        assert sum("fixture result is ready." in str(row["content"]) for row in first) == 1
        assert sum("默认命令 shell" in str(row["content"]) for row in first) == 1
        for earlier, later in ((first, second), (second, third)):
            assert later[:len(earlier)] == earlier
            assert [row["role"] for row in later[len(earlier):]] == ["assistant", "tool"]

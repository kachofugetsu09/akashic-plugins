"""后台任务唤醒失败记录 Control(failure) 及流内空闲超时重试回归测试。"""
from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from plugins.channels.contract import CHANNEL_INPUT_V2 as CHANNEL_INPUT, ChannelInboundMessage
from plugins.jobs.contract import JOB_NOTICES, JobOutcome, JobWatch
from plugins.ledger.contract import Control, Output, ToolResult
from tests.test_background_jobs import _finished, _job_sources, _rows_until, _send
from tests.test_default_reply import application, live_root


def _immediate_failure_wake_sources(sources: Path) -> None:
    _job_sources(sources)
    provider = sources / "test_provider/plugin.py"
    text = provider.read_text()
    text = text.replace(
        "from plugins.models.contract import LLMResponse, ToolCall",
        "from plugins.models.contract import InvalidRequestError, LLMResponse, ToolCall",
    )
    text = text.replace(
        '            return LLMResponse("finished")',
        '            if len(calls) == 3:\n'
        '                raise InvalidRequestError("wake failed immediately").exception()\n'
        '            return LLMResponse("finished")',
    )
    provider.write_text(text)


def _mid_wake_failure_sources(sources: Path) -> None:
    _job_sources(sources)
    provider = sources / "test_provider/plugin.py"
    text = provider.read_text()
    text = text.replace(
        "from plugins.models.contract import LLMResponse, ToolCall",
        "from plugins.models.contract import InvalidRequestError, LLMResponse, ToolCall",
    )
    text = text.replace(
        '            return LLMResponse("finished")',
        '            if len(calls) == 3:\n'
        '                return LLMResponse(None, [ToolCall("provider-call", "write_evidence", {})])\n'
        '            if len(calls) == 4:\n'
        '                raise InvalidRequestError("wake failed after tool").exception()\n'
        '            return LLMResponse("finished")',
    )
    provider.write_text(text)


def _stream_timeout_retry_wake_sources(sources: Path) -> None:
    _job_sources(sources)
    provider = sources / "test_provider/plugin.py"
    text = provider.read_text()
    text = text.replace(
        "from plugins.models.contract import LLMResponse, ToolCall",
        "from plugins.models.contract import LLMResponse, ToolCall, provider_stream_error",
    )
    text = text.replace(
        "model = _BoundChat(descriptor, Driver(), store)",
        "model = _BoundChat(descriptor, Driver(), store, max_attempts=3)",
    )
    text = text.replace(
        '            return LLMResponse("finished")',
        '            if len(calls) == 3:\n'
        '                raise provider_stream_error({"message": "agy_tui_error: agy: no stream progress in 110s:..."})\n'
        '            return LLMResponse("finished")',
    )
    provider.write_text(text)


def _stream_timeout_exhausted_wake_sources(sources: Path) -> None:
    _job_sources(sources)
    provider = sources / "test_provider/plugin.py"
    text = provider.read_text()
    text = text.replace(
        "from plugins.models.contract import LLMResponse, ToolCall",
        "from plugins.models.contract import LLMResponse, ToolCall, provider_stream_error",
    )
    text = text.replace(
        "model = _BoundChat(descriptor, Driver(), store)",
        "model = _BoundChat(descriptor, Driver(), store, max_attempts=2)",
    )
    text = text.replace(
        '            return LLMResponse("finished")',
        '            if len(calls) in {3, 4}:\n'
        '                raise provider_stream_error({"message": "agy_tui_error: agy: no stream progress in 110s:..."})\n'
        '            return LLMResponse("finished")',
    )
    provider.write_text(text)


def _unexpected_cancel_wake_sources(sources: Path) -> None:
    _job_sources(sources)
    provider = sources / "test_provider/plugin.py"
    text = provider.read_text()
    text = text.replace(
        "from plugins.models.contract import LLMResponse, ToolCall",
        "import asyncio\nfrom plugins.models.contract import LLMResponse, ToolCall",
    )
    text = text.replace(
        '            return LLMResponse("finished")',
        '            if len(calls) == 3:\n'
        '                raise asyncio.CancelledError("internal abort")\n'
        '            return LLMResponse("finished")',
    )
    provider.write_text(text)


def _composition_error_wake_sources(sources: Path) -> None:
    _job_sources(sources)
    provider = sources / "test_provider/plugin.py"
    text = provider.read_text()
    text = text.replace(
        "from plugins.models.contract import LLMResponse, ToolCall",
        "from agent.plugin_composition import CompositionError\nfrom plugins.models.contract import LLMResponse, ToolCall",
    )
    text = text.replace(
        '            return LLMResponse("finished")',
        '            if len(calls) == 3:\n'
        '                raise CompositionError("MISSING_CAPABILITY", "reply capability temporarily unavailable")\n'
        '            return LLMResponse("finished")',
    )
    provider.write_text(text)


@pytest.mark.asyncio
async def test_wake_writes_failure_control_when_first_model_call_fails(tmp_path: Path) -> None:
    async with application(tmp_path, replying=True, extra_sources=_immediate_failure_wake_sources) as (log, host):
        calls, gate = await _send(host)
        await _rows_until(log, lambda rows: _finished(rows, 1))
        gate.set()

        rows = await _rows_until(
            log, lambda items: any(isinstance(item.body, Control) and item.body.action == "failure" for item in items),
        )
        control = next(item for item in rows if isinstance(item.body, Control) and item.body.action == "failure")
        assert control.source == "job:fake-1"
        assert isinstance(control.body, Control)
        assert control.body.through_seq >= 0
        assert control.body.through_seq < control.seq
        assert "wake failed immediately" in (control.body.reason or "")

        # 唤醒失败撤回领取，下一次用户输入仍能看到后台任务结算结果。
        async with live_root(host) as root:
            await root.context.require(CHANNEL_INPUT)(
                "test:room",
                "u2",
                ChannelInboundMessage("test", "user", "room", "follow up", datetime(2026, 9, 5, tzinfo=UTC), {}),
            )
        await _rows_until(log, lambda items: _finished(items, 2))
        assert any("fixture result is ready." in str(row["content"]) for row in calls[-1].messages)


@pytest.mark.asyncio
async def test_wake_writes_failure_control_covering_partial_tool_step(tmp_path: Path) -> None:
    async with application(tmp_path, replying=True, shell=True, extra_sources=_mid_wake_failure_sources) as (log, host):
        _calls, gate = await _send(host)
        await _rows_until(log, lambda rows: _finished(rows, 1))
        gate.set()

        rows = await _rows_until(
            log, lambda items: any(isinstance(item.body, Control) and item.body.action == "failure" for item in items),
        )
        wake_output = next(
            item for item in rows if item.source == "job:fake-1" and isinstance(item.body, Output)
        )
        tool_result = next(item for item in rows if item.seq > wake_output.seq and isinstance(item.body, ToolResult))
        control = next(item for item in rows if isinstance(item.body, Control) and item.body.action == "failure")
        assert control.source == "job:fake-1"
        assert isinstance(control.body, Control)
        assert control.body.through_seq >= tool_result.seq
        assert control.body.through_seq < control.seq
        assert "wake failed after tool" in (control.body.reason or "")


@pytest.mark.asyncio
async def test_wake_retries_and_recovers_from_stream_idle_timeout(tmp_path: Path) -> None:
    async with application(tmp_path, replying=True, extra_sources=_stream_timeout_retry_wake_sources) as (log, host):
        calls, gate = await _send(host)
        await _rows_until(log, lambda rows: _finished(rows, 1))
        gate.set()

        rows = await _rows_until(log, lambda items: _finished(items, 2))
        assert len(calls) == 4
        assert not any(isinstance(item.body, Control) and item.body.action == "failure" for item in rows)
        assert any(item.source == "job:fake-1" and isinstance(item.body, Output) and item.body.finish == "complete" for item in rows)


@pytest.mark.asyncio
async def test_wake_timeout_budget_exhausted_records_single_failure(tmp_path: Path) -> None:
    async with application(tmp_path, replying=True, extra_sources=_stream_timeout_exhausted_wake_sources) as (log, host):
        calls, gate = await _send(host)
        await _rows_until(log, lambda rows: _finished(rows, 1))
        gate.set()

        rows = await _rows_until(
            log, lambda items: any(isinstance(item.body, Control) and item.body.action == "failure" for item in items),
        )
        assert len(calls) == 4
        failures = [item for item in rows if isinstance(item.body, Control) and item.body.action == "failure"]
        assert len(failures) == 1
        assert failures[0].source == "job:fake-1"

        async with live_root(host) as root:
            await root.context.require(CHANNEL_INPUT)(
                "test:room",
                "u2",
                ChannelInboundMessage("test", "user", "room", "follow up", datetime(2026, 9, 5, tzinfo=UTC), {}),
            )
        await _rows_until(log, lambda items: _finished(items, 2))
        assert any("fixture result is ready." in str(row["content"]) for row in calls[-1].messages)


@pytest.mark.asyncio
async def test_wake_records_failure_on_unexpected_cancelled_error_while_task_active(tmp_path: Path) -> None:
    async with application(tmp_path, replying=True, extra_sources=_unexpected_cancel_wake_sources) as (log, host):
        calls, gate = await _send(host)
        await _rows_until(log, lambda rows: _finished(rows, 1))
        gate.set()

        rows = await _rows_until(
            log, lambda items: any(isinstance(item.body, Control) and item.body.action == "failure" for item in items),
        )
        assert len(calls) == 3
        failures = [item for item in rows if isinstance(item.body, Control) and item.body.action == "failure"]
        assert len(failures) == 1
        assert isinstance(failures[0].body, Control)
        assert "CancelledError" in (failures[0].body.reason or "")


@pytest.mark.asyncio
async def test_wake_does_not_rerun_when_failure_already_recorded(tmp_path: Path) -> None:
    async with application(tmp_path, replying=True, extra_sources=_immediate_failure_wake_sources) as (log, host):
        calls, gate = await _send(host)
        await _rows_until(log, lambda rows: _finished(rows, 1))
        gate.set()

        await _rows_until(
            log, lambda items: any(isinstance(item.body, Control) and item.body.action == "failure" for item in items),
        )
        call_count = len(calls)

        # 模拟重启恢复再次触发同一 job 的唤醒：不应再次执行模型或写入重复 failure。
        async with live_root(host) as root:
            jobs = root.context.require(JOB_NOTICES)
            notice = jobs._board.settle(  # noqa: SLF001
                JobWatch(
                    "test:room",
                    "conversation",
                    "fake-1",
                    "shell",
                    "fake",
                    "collect()",
                    lambda: _resolved_outcome(),
                ),
                JobOutcome("succeeded", "fixture result is ready."),
            )
            await jobs._wake(notice)  # noqa: SLF001

        rows = await _rows_until(
            log, lambda items: any(isinstance(item.body, Control) and item.body.action == "failure" for item in items),
        )
        failures = [item for item in rows if isinstance(item.body, Control) and item.body.action == "failure"]
        assert len(failures) == 1
        assert len(calls) == call_count


async def _resolved_outcome() -> JobOutcome:
    return JobOutcome("succeeded", "fixture result is ready.")


@pytest.mark.asyncio
async def test_wake_preserves_composition_error_without_writing_failure(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    import asyncio
    import logging

    caplog.set_level(logging.WARNING)
    async with application(tmp_path, replying=True, extra_sources=_composition_error_wake_sources) as (log, host):
        calls, gate = await _send(host)
        await _rows_until(log, lambda rows: _finished(rows, 1))
        gate.set()

        loop = asyncio.get_running_loop()
        deadline = loop.time() + 5.0
        while "[skipped] 后台任务完成唤醒没有执行" not in caplog.text:
            assert loop.time() < deadline
            await asyncio.sleep(0.01)

        async with live_root(host) as root:
            await root.context.require(CHANNEL_INPUT)(
                "test:room",
                "u2",
                ChannelInboundMessage("test", "user", "room", "follow up", datetime(2026, 9, 5, tzinfo=UTC), {}),
            )
        rows = await _rows_until(log, lambda items: _finished(items, 2))
        assert not any(isinstance(item.body, Control) and item.body.action == "failure" for item in rows)
        assert any("fixture result is ready." in str(row["content"]) for row in calls[-1].messages)

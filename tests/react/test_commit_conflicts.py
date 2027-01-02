"""草稿只与生成期间的同源事实竞争，事务失败不能留下半次提交。"""
import asyncio
from contextlib import asynccontextmanager, closing
from unittest.mock import AsyncMock, Mock

import pytest

from plugins.content.plugin import check_text
from plugins.ledger.contract import CallRef, ContentPart, Control, Input, Output, ToolCall, ToolResult
from plugins.ledger.log import MessageLog
from plugins.models.contract import LLMResponse, ModelRequest
from plugins.react import plugin


@pytest.mark.asyncio
@pytest.mark.parametrize("transactional", [True, False])
@pytest.mark.parametrize("race", ["other", "input", "control", "output", "pending_result", "closed_result"])
async def test_commit_checks_only_new_source_facts(tmp_path, monkeypatch, transactional, race):
    with closing(MessageLog(tmp_path / "sessions.db")) as log:
        reader = log.reader("s").incremental()
        source = "job:new"
        other = log.writer("s", author="user", source="conversation", body_types=(Input,), content={})
        other.append("history", Input(()))
        output = log.writer("s", author="assistant", source=source, body_types=(Output,),
                            content={"text": check_text}, check_call=lambda call: None)
        if race.endswith("_result"):
            log.save_binding("tool", {"target": "example"})
            output.append("call", Output((ToolCall("tool", {}),), "continue"))
            if race == "closed_result":
                output.append("closed", Output((), "quiet"))
        before = reader.head()
        state = log.owner("generation")

        def check_start(tx):
            tx.save("commit", {}, expected_version=None)

        @asynccontextmanager
        async def complete(*args, **kwargs):
            # 固定请求读面之后、提交之前有新写入。额外的他源消息不应进入竞争扫描。
            other.append("other", Input(()))
            if race == "input":
                log.writer("s", author="user", source=source, body_types=(Input,), content={}).append("in", Input(()))
            elif race == "control":
                log.writer("s", author="app", source=source, body_types=(Control,), content={}).append(
                    "stop", Control("pause", before))
            elif race == "output":
                output.append("winner", Output((), "quiet"))
            elif race.endswith("_result"):
                ref = CallRef("call", 0)
                log.writer("s", author="tool", source=source, body_types=(ToolResult,), content={},
                           call_ref=ref).append("result", ToolResult(ref, "success", ()))
            yield LLMResponse("draft"), {}, "draft", ModelRequest(messages=())

        monkeypatch.setattr(plugin, "_complete", complete)
        scan = Mock(wraps=reader.scan)
        monkeypatch.setattr(reader, "scan", scan)
        text = ContentPart("text", "draft")
        draft = plugin.react(
            reader, output, model=Mock(), context=Mock(), projection=Mock(facts=Mock(return_value=text)),
            content=Mock(decode=AsyncMock(return_value=((text,), {}))), materials=AsyncMock(return_value={}),
            tools=Mock(execute=AsyncMock(), parallel=Mock(return_value=False)), max_steps=4, max_output_tokens=100,
            state=state if transactional else None, check_start=check_start,
        )
        if race in {"other", "closed_result"}:
            assert (await draft).message_id == "draft"
            assert (state.read("commit") is not None) == transactional
        else:
            with pytest.raises(asyncio.CancelledError):
                await draft
            assert reader.get("draft") is None
            assert state.read("commit") is None
        if transactional or race != "other":
            assert scan.call_args.kwargs == {"source": source, "after_seq": before}

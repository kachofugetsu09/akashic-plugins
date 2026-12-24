"""首步结算必须看到菜单准备期间已写入的回执。"""
from contextlib import closing
from types import SimpleNamespace
from typing import Any

import pytest

from plugins.ledger.contract import CallRef, ContentPart, Output, ToolCall, ToolResult
from plugins.ledger.log import MessageLog
from plugins.content.plugin import check_text
from plugins.react.plugin import react


class MaterialsReached(Exception):
    pass


@pytest.mark.asyncio
async def test_result_arriving_before_react_prevents_duplicate_execution(tmp_path):
    with closing(MessageLog(tmp_path / "sessions.db")) as log:
        log.save_binding("tool", {"target": "example"})
        reader = log.reader("s")
        output = log.writer("s", source="conversation", author="assistant", body_types=(Output,),
                            content={}, check_call=lambda call: None)
        call = output.append("call", Output((ToolCall("tool", {}),), "continue"))
        initial = await reader.committed_window_async(None)
        ref = CallRef("call", 0)
        results = log.writer("s", source="conversation", author="tool", body_types=(ToolResult,),
                             call_ref=ref, content={"text": check_text})
        result = results.append("result", ToolResult(ref, "success", (ContentPart("text", "done"),)))

        async def materials(messages):
            assert messages == (call, result)
            raise MaterialsReached

        # Stop before model generation. Trying to settle the old call would need tools.execute.
        tools: Any = SimpleNamespace(name=lambda binding: "example", parallel=lambda binding: False)
        unused: Any = None
        with pytest.raises(MaterialsReached):
            await react(reader, output, initial_snapshot=initial, materials=materials, tools=tools,
                        max_steps=4, max_output_tokens=100, context=unused, model=unused,
                        projection=unused, content=unused)
        assert reader.snapshot() == (call, result)

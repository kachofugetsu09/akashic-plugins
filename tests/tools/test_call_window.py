"""新来源的工具只裁掉有效摘要覆盖的他源前缀，投影仍以真正的 Turn 边界为准。"""
from contextlib import closing

from plugins.ledger.contract import CallRef, HistoryWindow, Input, Output, ToolCall, ToolResult
from plugins.ledger.log import MessageLog
from plugins.tools.api import MessageReply


def test_call_source_preserves_interleaved_tail_and_rechecks_revision(tmp_path):
    with closing(MessageLog(tmp_path / "sessions.db")) as log:
        log.save_binding("tool", {"target": "example"})
        reader = log.reader("s")
        user = log.writer("s", author="user", source="conversation", body_types=(Input,), content={})
        old = user.append("old", Input(()))
        window = reader.covered_window(through_seq=old.seq, anchor="old", count=1, holes=())
        assert window is not None and window.revision is not None
        recent = user.append("recent", Input(()))
        output = log.writer("s", author="assistant", source="job:new", body_types=(Output,),
                            content={}, check_call=lambda call: None)
        call = output.append("call", Output((ToolCall("tool", {}),), "continue"))
        user.append("later", Input(()))
        ref = CallRef("call", 0)
        writer = log.writer("s", author="tool", source="job:new", body_types=(ToolResult,), call_ref=ref, content={})

        def prepare(start):
            return MessageReply("result", ref, reader, writer, lambda tx: None, window=start).source()

        source = prepare(window)
        assert source.after_seq == -1
        assert source.messages == (recent, call)
        stale = HistoryWindow(window.after_seq, window.revision + 1)
        assert prepare(stale).messages == prepare(None).messages == (old, recent, call)

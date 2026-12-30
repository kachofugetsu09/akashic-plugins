"""回想查询的缓存许可与工具记录的落盘时序。"""
from pathlib import Path

from plugins.akasha.contract import Recall, ToolSource
from plugins.akasha.inspector import RecallInspector
from plugins.content.plugin import check_text
from plugins.ledger.contract import CallRef, ContentPart, Control, Input, Output, ToolCall
from plugins.ledger.log import MessageLog
from plugins.tools.contract import durable_call_key
from plugins.turn_projection.plugin import TurnProjection


def test_abandoned_turn_can_gain_tool_recall_after_closure(tmp_path: Path) -> None:
    log = MessageLog(tmp_path / "ledger.db")
    try:
        inputs = log.writer("s1", author="user", source="web", body_types=(Input,), content={"text": check_text})
        outputs = log.writer("s1", author="assistant", source="web", body_types=(Output,),
                             content={"text": check_text}, check_call=lambda _: None)
        controls = log.writer("s1", author="app", source="web", body_types=(Control,), content={})
        log.save_binding("memory", {"artifact": "memory-v1"})
        _ = inputs.append("question", Input((ContentPart("text", "hello"),)))
        call = outputs.append("request", Output((ToolCall("memory", {}),), "continue"))
        _ = controls.append("stop", Control("abandon", call.seq))
        records: dict[str, Recall] = {}
        inspector = RecallInspector(read=records.get, legacy_page=lambda _: ((), None), catalog=log.catalog())
        projection = TurnProjection()
        first = inspector.for_turn("s1", "question", "web", projection)
        assert first["pending"] is False and first["items"] == [] and first["cacheable"] is False

        ref = CallRef("request", 0)
        records["tool:" + durable_call_key(ref)] = Recall(
            learning_binding="b1", graph_version=1, source=ToolSource(session_id="s1", call_ref=ref),
            timestamp=call.recorded_at, limit=1, hits=(), active_basin_count=0, pushes=0, residual_l1=0,
        )
        late = inspector.for_turn("s1", "question", "web", projection)
        assert late["items"] and late["cacheable"] is False
        _ = inputs.append("next", Input((ContentPart("text", "again"),)))
        _ = outputs.append("answer", Output((ContentPart("text", "ok"),), "complete"))
        closed = inspector.for_turn("s1", "next", "web", projection)
        assert closed["items"] == [] and closed["cacheable"] is True
    finally:
        log.close()

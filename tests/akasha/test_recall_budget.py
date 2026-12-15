"""Akasha 召回的会话级累计字节上限测试。"""
from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from plugins.akasha.contract import ContextSource, Hit, Recall
from plugins.akasha.learning import Learning, LearningConfig
from plugins.akasha.recalls import (
    RecallRecords,
    context_identity,
    render_materials,
)
from plugins.akasha.runtime import query_inputs, window_state
from plugins.content.plugin import check_text
from plugins.ledger.contract import ContentPart, Input, Message
from plugins.ledger.log import MessageLog, SessionAttributes


def _user_msg(message_id: str, seq: int, text: str = "hello") -> Message:
    return Message(
        message_id=message_id,
        session_id="s1",
        seq=seq,
        recorded_at=datetime(2026, 12, 15, tzinfo=UTC),
        author="user",
        source="web",
        body=Input(parts=(ContentPart(kind="text", value=text),)),
    )


def _recall(seq: int, *, presented_ids: tuple[str, ...], presented_bytes: int, hits: tuple[Hit, ...] = ()) -> Recall:
    if presented_ids and not hits:
        hits = (
            Hit(
                node_id=seq,
                session_id="s1",
                message_ids=presented_ids,
                score=0.9,
                lane="dense",
                sources=("dense",),
                basin_ids=(),
            ),
        )
    return Recall(
        learning_binding="b1",
        graph_version=10,
        source=ContextSource(kind="context", session_id="s1", source="web", through_seq=seq),
        timestamp=datetime(2026, 12, 15, tzinfo=UTC),
        limit=8,
        hits=hits,
        presented_message_ids=presented_ids,
        presented_bytes=presented_bytes,
        active_basin_count=0,
        pushes=0,
        residual_l1=0.0,
    )


def test_window_state_accumulates_presented_bytes(tmp_path: Path) -> None:
    log = MessageLog(tmp_path / "ledger.db")
    try:
        records = RecallRecords(log.owner("akasha"))
        m1 = _user_msg("m1", 1)
        m2 = _user_msg("m2", 2)
        records.save(context_identity("s1", "web", "m1"), _recall(1, presented_ids=("h1",), presented_bytes=1200))
        records.save(context_identity("s1", "web", "m2"), _recall(2, presented_ids=("h2",), presented_bytes=800))

        seen, used_bytes = window_state((m1, m2), records)
        assert {"m1", "m2", "h1", "h2"} <= seen
        assert used_bytes == 2000

        # 压缩后快照只剩新消息时，累计字节从新窗口重新计算
        m3 = _user_msg("m3", 3)
        seen_after, used_after = window_state((m3,), records)
        assert seen_after == {"m3"}
        assert used_after == 0
    finally:
        log.close()


def test_render_materials_respects_max_bytes(tmp_path: Path) -> None:
    log = MessageLog(tmp_path / "ledger.db")
    try:
        log.ensure_session("s1", SessionAttributes())
        log.ensure_session("s2", SessionAttributes())
        w1 = log.writer("s1", author="user", source="web", body_types=(Input,), content={"text": check_text})
        w2 = log.writer("s2", author="user", source="web", body_types=(Input,), content={"text": check_text})
        w1.append("r1", Input(parts=(ContentPart(kind="text", value="first recalled memory " + "x" * 120),)))
        w2.append("r2", Input(parts=(ContentPart(kind="text", value="second recalled memory " + "y" * 120),)))

        recall = _recall(
            1,
            presented_ids=(),
            presented_bytes=0,
            hits=(
                Hit(node_id=1, session_id="s1", message_ids=("r1",), score=0.9, lane="dense", sources=("dense",), basin_ids=()),
                Hit(node_id=2, session_id="s2", message_ids=("r2",), score=0.8, lane="dense", sources=("dense",), basin_ids=()),
            ),
        )
        class _StubLearning:
            @staticmethod
            def text(message: Message) -> str:
                return str(message.body.parts[0].value)

        full = render_materials("id-full", recall, _StubLearning(), log.catalog(), max_chars=12000)  # type: ignore[arg-type]
        full_reminders = full["reminders"]
        full_refs = full["references"]
        assert isinstance(full_reminders, tuple) and len(full_reminders) == 1
        assert isinstance(full_refs, tuple) and len(full_refs) == 2

        full_bytes = len(str(full_reminders[0]["text"]).encode("utf-8"))
        capped = render_materials("id-cap", recall, _StubLearning(), log.catalog(), max_chars=12000, max_bytes=full_bytes - 20)  # type: ignore[arg-type]
        capped_reminders = capped["reminders"]
        capped_refs = capped["references"]
        assert isinstance(capped_reminders, tuple) and len(capped_reminders) == 1
        assert isinstance(capped_refs, tuple) and len(capped_refs) == 1
        assert len(str(capped_reminders[0]["text"]).encode("utf-8")) <= full_bytes - 20
    finally:
        log.close()


@pytest.mark.asyncio
async def test_query_inputs_stops_when_session_byte_cap_reached(tmp_path: Path) -> None:
    log = MessageLog(tmp_path / "ledger.db")
    try:
        records = RecallRecords(log.owner("akasha"))
        m1 = _user_msg("m1", 1)
        m2 = _user_msg("m2", 2)
        records.save(context_identity("s1", "web", "m1"), _recall(1, presented_ids=("h1",), presented_bytes=512))

        # 已达上限时直接返回空材料，不触发检索或嵌入调用
        async def fail_embed(_texts: list[str]) -> list[list[float]]:
            raise AssertionError("embed_batch should not be called when session cap is reached")

        result = await query_inputs(
            (m2,),
            (m1, m2),
            "web",
            identity=context_identity("s1", "web", "m2"),
            cycle=None,  # type: ignore[arg-type]
            state=None,  # type: ignore[arg-type]
            catalog=None,  # type: ignore[arg-type]
            embeddings=None,  # type: ignore[arg-type]
            learning_binding="b1",
            learning=None,  # type: ignore[arg-type]
            rule=LearningConfig(embedding_model="test", dimension=4, sources=("web",)),
            records=records,
            embed_batch=fail_embed,
            limit=8,
            max_chars=12000,
            max_session_bytes=512,
        )
        assert result == {}
        saved = records.read(context_identity("s1", "web", "m2"))
        assert saved is not None
        assert saved.hits == ()
        assert saved.presented_bytes == 0
    finally:
        log.close()

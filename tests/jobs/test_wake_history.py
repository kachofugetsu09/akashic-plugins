"""后台唤醒从账本读取摘要后的尾部，直至工具收尾和渠道回传。"""
import asyncio
from contextlib import aclosing
from pathlib import Path

import pytest

from plugins.compaction.records import SummaryRecord, SummaryRecords
from plugins.content.plugin import check_text
from plugins.ledger.contract import ContentPart, Output
from tests.test_background_jobs import _job_sources, _send
from tests.test_default_reply import application


def _wake_with_tool(sources: Path) -> None:
    _job_sources(sources)
    provider = sources / "test_provider/plugin.py"
    provider.write_text(provider.read_text().replace(
        "if len(business) == 1:", "if len(business) in (1, 3):",
    ).replace('"start_job", {}', '"start_job" if len(business) == 1 else "write_evidence", {}'))


@pytest.mark.asyncio
async def test_compacted_job_wake_reads_only_tail(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async with application(tmp_path, replying=True, compaction=True, extra_sources=_wake_with_tool) as (log, host):
        session = "test:room"
        reader = log.reader(session)
        writers = [log.writer(session, author="assistant", source=source, body_types=(Output,),
                              content={"text": check_text}) for source in ("conversation", "job:old")]
        ids = tuple(f"old-{i}" for i in range(1025))
        body = Output((ContentPart("text", "old history"),), "complete")

        def seed(tx):
            for i, identity in enumerate(ids):
                tx.append(writers[i % 2], identity, body)

        log.owner("seed").transact(seed)
        covered = reader.head()
        record = SummaryRecord(
            reference="fixture", session_id=session, generation=1, parent=None, content="saved checkpoint",
            through_seq=covered, anchor=ids[-1], count=len(ids), summary_message_ids=ids,
            trigger="imported", context_window=0, max_output_tokens=0, keep_recent_tokens=0,
            tokens_before=0, tokens_after=0,
        )
        await SummaryRecords(log.owner("plugin:compaction")).publish(record, reader, parent=None)
        calls, gate = await _send(host)
        async with asyncio.timeout(10), aclosing(reader.follow_heads()) as heads:
            async for head in heads:
                if reader.latest_finished_output_seq("conversation", after_seq=covered, through_seq=head) is not None:
                    break

        # 既检查窗口请求（已有热缓存时也不能索取完整历史），也检查 SQL 返回给解码器的每一行。
        starts: list[int] = []
        reader_type = type(reader)
        committed = reader_type.committed_snapshot

        def snapshot(current, *, through_seq=None, after_seq=-1):
            if current.session_id == session:
                starts.append(after_seq)
            return committed(current, through_seq=through_seq, after_seq=after_seq)

        monkeypatch.setattr(reader_type, "committed_snapshot", snapshot)
        decoded: list[int] = []
        decode = log._decode

        def observe(row, *, cache=True):
            if row["session_key"] == session:
                decoded.append(row["seq"])
            return decode(row, cache=cache)

        monkeypatch.setattr(log, "_decode", observe)
        gate.set()
        async with asyncio.timeout(10):
            while (final := reader.latest_finished_output_seq(
                "job:fake-1", after_seq=covered, through_seq=reader.head(),
            )) is None:
                await asyncio.sleep(0.01)
            identity = reader.seq_ids(after_seq=final - 1, through_seq=final)[0][1]
            while not any(identity in path.read_text() for path in (tmp_path / "workspace").rglob("sent.jsonl")):
                await asyncio.sleep(0.01)

        assert len(calls) == 4
        assert "saved checkpoint" in str(calls[2].messages)
        assert "fixture result is ready." in str(calls[2].messages)
        assert "written" in str(calls[3].messages)
        assert starts and min(starts) == covered
        assert decoded and min(decoded) > covered

import asyncio
import threading
from contextlib import closing
import json
import sqlite3

import pytest

from core.common.frozen_json import freeze_json
from plugins.ledger.artifact_store import ArtifactStore
from plugins.ledger.attachments import ChannelAttachmentArtifactStore
from plugins.ledger.contract import AttachmentKind, ContentPart, ContentReferences, Input, WriterExpired
from plugins.ledger.log import MessageConflict, MessageLog, SessionAttributes


def test_saved_binding_conflicts_on_hit_and_after_reopen(tmp_path):
    path = tmp_path / "sessions.db"
    descriptor = {"z": [{"text": "测试"}], "a": True}
    with closing(MessageLog(path)) as log:
        log.save_binding("same", descriptor)
        descriptor["a"] = 1
        with pytest.raises(MessageConflict):
            log.save_binding("same", descriptor)
    with closing(MessageLog(path)) as log:
        with pytest.raises(MessageConflict):
            log.save_binding("same", descriptor)
        assert log.read_binding("same") == freeze_json({"z": [{"text": "测试"}], "a": True})
        assert log.read_binding("same")["a"] is True


def test_session_attributes_follow_commits_without_polluting_snapshots(tmp_path):
    path = tmp_path / "sessions.db"
    with closing(MessageLog(path)) as log, closing(sqlite3.connect(path)) as db:
        reader = log.reader("s")
        with pytest.raises(ValueError, match="尚未接纳"):
            _ = reader.attributes
        initial = SessionAttributes()
        log.ensure_session("s", initial)
        assert reader.attributes == log.reader("s").attributes == initial
        with reader.read_snapshot():
            assert reader.attributes == initial
            with db:
                db.execute("UPDATE sessions SET attributes=? WHERE key='s'",
                           (json.dumps({"visibility": "internal", "learning": "excluded"}),))
            assert reader.attributes == initial
        assert reader.attributes == SessionAttributes(visibility="internal", learning="excluded")
        with db:
            db.execute("DELETE FROM sessions WHERE key='s'")
        with pytest.raises(ValueError, match="尚未接纳"):
            _ = reader.attributes
        assert log.ensure_session("s", initial) == reader.attributes == initial


@pytest.mark.asyncio
async def test_session_initializer_rollback_and_external_replacement(tmp_path):
    path = tmp_path / "sessions.db"
    scoped = SessionAttributes.scoped({"project": "one"})
    with closing(MessageLog(path)) as log, closing(sqlite3.connect(path)) as db:
        owner = log.owner("project")

        def reject(session_id, attributes, tx):
            tx.save(session_id, {"state": "pending"}, expected_version=None)
            raise ValueError("reject admission")

        with pytest.raises(ValueError, match="reject admission"):
            await log.ensure_session_async("s", scoped, initializers=((owner, reject),))
        assert not log.catalog().exists("s")
        assert owner.read("s") is None
        assert await log.ensure_session_async("s", SessionAttributes()) == SessionAttributes()
        assert log.ensure_session("s", SessionAttributes(), initializers=((owner, reject),)) == SessionAttributes()
        with pytest.raises(MessageConflict):
            await log.ensure_session_async("s", scoped)
        with db:
            db.execute("DELETE FROM sessions WHERE key='s'")
        assert await log.ensure_session_async("s", scoped) == log.reader("s").attributes == scoped


@pytest.mark.asyncio
async def test_replay_precedes_owner_checks_and_expiry(tmp_path):
    path = tmp_path / "sessions.db"
    body = Input((ContentPart("text", "hello"),))
    metadata = {"source": {"revision": 1}}
    receipts = []
    checks = []

    def checked(part):
        checks.append(part)
        return ContentReferences()

    def committed(message, created):
        receipts.append((message, created))

    with closing(MessageLog(path)) as log:
        writer = log.writer("s", author="user", source="conversation", body_types=(Input,),
                            content={"text": checked}, message_metadata_keys=frozenset(metadata))
        original = await writer.append_async("id", body, metadata=metadata, on_commit=committed)
        assert await writer.append_async("id", body, metadata=metadata, on_commit=committed) == original
        with pytest.raises(MessageConflict):
            await writer.prepare_async("id", Input((ContentPart("text", "changed"),)), metadata=metadata)
        with pytest.raises(MessageConflict):
            await writer.prepare_async("id", body, metadata={"source": {"revision": True}})
        assert checks == list(body.parts)
        prepared = await writer.prepare_async("late", body)
        writer.expire()
        with pytest.raises(WriterExpired):
            await log.owner("source").transact_async(lambda tx: tx.append_prepared(prepared))
        with pytest.raises(WriterExpired):
            await writer.append_async("new", body)
        assert await writer.append_async("id", body, metadata=metadata, on_commit=committed) == original
        assert receipts == [(original, True), (original, False), (original, False)]
    with closing(MessageLog(path)) as reopened:
        assert reopened.reader("s").read() == (original,)


@pytest.mark.asyncio
async def test_attachment_visibility_after_rollback_and_in_pinned_snapshot(tmp_path):
    path = tmp_path / "sessions.db"
    with closing(MessageLog(path)) as log, closing(ArtifactStore(path)) as store:
        artifacts = ChannelAttachmentArtifactStore(workspace=tmp_path, metadata_store=store)
        ref = await artifacts.import_bytes(b"hello", kind=AttachmentKind.FILE, filename="note.txt", media_type="text/plain")
        reader = log.reader("s")
        writer = log.writer("s", author="user", source="conversation", body_types=(Input,),
                            content={"artifact_ref": lambda part: ContentReferences(artifact_ids=(ref.artifact_id,))})

        def reject(tx):
            tx.append(writer, "retry", Input(()))
            assert reader.attachments("retry") == ()
            raise ValueError("abort")

        with pytest.raises(ValueError, match="abort"):
            log.owner("source").transact(reject)
        with pytest.raises(LookupError):
            reader.attachments("retry")
        body = Input((ContentPart("artifact_ref", ref.artifact_id),))
        await writer.append_async("retry", body)
        with reader.read_snapshot():
            assert reader.head() == 0
            await asyncio.to_thread(writer.append, "empty", Input(()))
            with pytest.raises(LookupError):
                reader.attachments("empty")
        assert reader.attachments_for(("retry", "empty", "retry")) == (ref, ref)
        with pytest.raises(LookupError):
            log.reader("other").attachments("empty")


@pytest.mark.asyncio
async def test_cached_admission_obeys_transaction_and_close(tmp_path):
    attributes = SessionAttributes()
    with closing(MessageLog(tmp_path / "sessions.db")) as log:
        log.ensure_session("s", attributes)
        writer = log.writer("s", author="user", source="conversation", body_types=(Input,), content={})
        owner = log.owner("source")
        entered = asyncio.Event()
        release = threading.Event()
        loop = asyncio.get_running_loop()

        def hold_writer(tx):
            with pytest.raises(RuntimeError, match="事务内写入"):
                log.ensure_session("s", attributes)
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(5), "读快照反向等待 writer"

        job = asyncio.create_task(asyncio.to_thread(owner.transact, hold_writer))
        try:
            await asyncio.wait_for(entered.wait(), 5)
            # 准备阶段读 WAL 快照，不需要占用写连接。
            prepared = await writer.prepare_async("next", Input(()))
            with log.reader("s").read_snapshot():
                with pytest.raises(RuntimeError, match="事务内写入"):
                    log.ensure_session("s", attributes)
                with pytest.raises(RuntimeError, match="active storage transaction"):
                    await log.ensure_session_async("s", attributes)
                with pytest.raises(RuntimeError, match="active storage transaction"):
                    await writer.prepare_async("nested", Input(()))
        finally:
            release.set()
            await job
        assert (await owner.transact_async(lambda tx: tx.append_prepared(prepared))).message_id == "next"
    with pytest.raises(sqlite3.ProgrammingError):
        log.ensure_session("s", attributes)
    with pytest.raises(sqlite3.ProgrammingError):
        await log.ensure_session_async("s", attributes)
    with pytest.raises(sqlite3.ProgrammingError):
        await writer.prepare_async("next", Input(()))

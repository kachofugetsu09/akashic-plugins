import asyncio
from contextlib import closing
from pathlib import Path
import sqlite3
import threading
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock

import pytest

from agent.plugin_composition import Context
from core.common.file_io import run_file_io
from plugins.content.plugin import check_text
from plugins.conversation.session_ops import SessionOperations, SessionPorts
from plugins.ledger import log as ledger
from plugins.ledger.contract import MESSAGE_CATALOG, MESSAGE_WRITERS, OWNER_STATE
from plugins.ledger.log import MessageLog
from plugins.ledger.services import MessageWriters, OwnerState


def _operations(log: MessageLog, root: Path) -> SessionOperations:
    services = {MESSAGE_CATALOG: log.catalog(), OWNER_STATE: OwnerState(log), MESSAGE_WRITERS: MessageWriters(log)}
    ctx = cast(Context, SimpleNamespace(
        data_root=root, require=services.__getitem__,
        require_runtime_identity=lambda *_: SimpleNamespace(plugin_id="conversation"),
    ))
    return SessionOperations(ctx, cast(SessionPorts, SimpleNamespace(check_text=check_text)))


@pytest.mark.asyncio
async def test_handoff_observes_commits_even_inside_old_snapshot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """The model sees committed changes even when a reader still holds an old view."""
    path = tmp_path / "sessions.db"
    with closing(MessageLog(path)) as log, closing(sqlite3.connect(path)) as db:
        ops = _operations(log, tmp_path)
        assert await ops.handoff("s") is None
        await ops._write_handoff("s", {"goal": "first"})
        worker = AsyncMock(wraps=run_file_io)
        monkeypatch.setattr(ledger, "run_file_io", worker)
        assert await ops.handoff("s") == {"goal": "first"}
        with log.reader("s").read_snapshot():
            old = ops._store.read("handoff:s")
            assert old is not None
            # Rewrite without bumping version, then remove and recreate the same key.
            with db:
                db.execute("UPDATE owner_records SET value=? WHERE key='handoff:s'", ('{"goal":"next"}',))
            assert await ops.handoff("s") == {"goal": "next"}
            with db:
                db.execute("DELETE FROM owner_records WHERE key='handoff:s'")
            assert await ops.handoff("s") is None
            with db:
                db.execute("INSERT INTO owner_records VALUES (?,?,?,?)",
                           ("plugin:conversation:handoff", "handoff:s", 0, '{"goal":"back"}'))
            assert await ops.handoff("s") == {"goal": "back"}
            assert ops._store.read("handoff:s") == old
        assert await ops.handoff("s") == {"goal": "back"}
        worker.assert_not_awaited()


@pytest.mark.asyncio
async def test_handoff_busy_and_internal_contention(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A busy SQLite statement and an occupied probe both yield to a worker."""
    with closing(MessageLog(tmp_path / "sessions.db")) as log, closing(sqlite3.connect(tmp_path / "busy")) as db:
        ops = _operations(log, tmp_path)
        await ops._write_handoff("s", {"goal": "read"})
        worker = AsyncMock(wraps=run_file_io)
        monkeypatch.setattr(ledger, "run_file_io", worker)
        # 1. Lock only the probe's attached database. Normal WAL readers remain available.
        db.execute("CREATE TABLE extra(owner TEXT, key TEXT, version INTEGER, value TEXT)")
        probe = log._probe_connection
        assert probe.execute("PRAGMA busy_timeout").fetchone()[0] == 0
        probe.execute("ATTACH ? AS held", (str(tmp_path / "busy"),))
        probe.execute("CREATE TEMP VIEW owner_records AS SELECT * FROM main.owner_records "
                      "UNION ALL SELECT * FROM held.extra")
        db.execute("BEGIN EXCLUSIVE")
        with pytest.raises(sqlite3.OperationalError) as busy:
            probe.execute("SELECT * FROM owner_records").fetchall()
        assert busy.value.sqlite_errorcode == sqlite3.SQLITE_BUSY
        assert await ops.handoff("s") == {"goal": "read"}
        worker.assert_awaited_once()
        db.rollback()
        probe.execute("DROP VIEW temp.owner_records")

        # 2. A blocked worker must leave the loop free to release admission.
        with log._probe_lock, log._read_admission:
            pending = asyncio.create_task(ops.handoff("s"))
            await asyncio.sleep(0)
            assert not pending.done()
        assert await pending == {"goal": "read"}
        assert worker.await_count == 2
        probe.execute("CREATE TEMP TABLE owner_records(bad TEXT)")
        with pytest.raises(sqlite3.OperationalError, match="no such column"):
            await ops.handoff("s")


@pytest.mark.asyncio
async def test_large_handoff_body_only_returns_on_worker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    with closing(MessageLog(tmp_path / "sessions.db")) as log:
        ops = _operations(log, tmp_path)
        record = {"goal": "花" * 4000}
        await ops._write_handoff("s", record)
        worker = AsyncMock(wraps=run_file_io)
        monkeypatch.setattr(ledger, "run_file_io", worker)
        # Fail if the event-loop connection converts any large TEXT result to Python.
        def check_size(value: bytes) -> str:
            assert len(value) <= 8192
            return value.decode()

        log._probe_connection.text_factory = check_size
        assert await ops.handoff("s") == record
        worker.assert_awaited_once()


@pytest.mark.asyncio
async def test_old_owner_store_reads_handoff_on_worker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """After a conversation reload, the retained ledger may expose only synchronous read."""
    with closing(MessageLog(tmp_path / "sessions.db")) as log:
        ops = _operations(log, tmp_path)
        await ops._write_handoff("s", {"goal": "retained"})
        store = ops._store
        loop_thread = threading.get_ident()

        def read(key: str):
            assert threading.get_ident() != loop_thread
            return store.read(key)

        monkeypatch.setattr(ops, "_store", SimpleNamespace(read=read))
        assert await ops.handoff("s") == {"goal": "retained"}
        assert await ops.handoff("missing") is None

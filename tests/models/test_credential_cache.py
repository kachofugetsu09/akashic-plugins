"""缓存须服从已提交的注册表内容与当前权限。"""
import asyncio
from contextlib import closing
import os
from pathlib import Path
import sqlite3
import threading
from types import MappingProxyType

import pytest

from plugins.models.settings import AddConnection, UpdateConnection
from plugins.models.store import ModelsStore


def registry(path: Path, name: str) -> ModelsStore:
    store = ModelsStore(path, path.parent / "backups")
    store.initialize()
    store.add_connection(AddConnection(
        0, "c", name, "openai-compatible", "http://localhost", "a", {"api_key": name},
    ))
    return store


@pytest.mark.asyncio
async def test_wal_reuse_with_same_stat_and_revision(tmp_path: Path):
    path = tmp_path / "models.db"
    wal = Path(f"{path}-wal")
    with closing(registry(path, "zero")) as store, closing(sqlite3.connect(path)) as db:
        handle = store.credential_handle("c", "a")
        db.execute("PRAGMA wal_autocheckpoint=0")
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")

        def change(value: str) -> None:
            with db:
                db.execute("UPDATE model_connections SET name=?, auth_payload=json_object('api_key',?)",
                           (value, value))

        change("aaaa")
        first = store.read_snapshot()
        assert first and first.connections["c"].name == "aaaa"
        value = await handle.read()
        assert isinstance(value, MappingProxyType) and value["api_key"] == "aaaa"
        assert await handle.read() is value
        stats = {file: file.stat() for file in (path, wal)}
        assert db.execute("PRAGMA wal_checkpoint(RESTART)").fetchone()[0] == 0
        change("bbbb")
        for file, before in stats.items():
            os.utime(file, ns=(before.st_atime_ns, before.st_mtime_ns))
            after = file.stat()
            assert (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_mode) == (
                after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_mode)
        second = store.read_snapshot()
        assert second and second.revision == first.revision and second.connections["c"].name == "bbbb"
        assert (await handle.read())["api_key"] == "bbbb"
        for file in (path, wal):
            file.chmod(0o644)
            with pytest.raises(RuntimeError, match="0600"):
                await handle.read()
            file.chmod(0o600)
        await handle.refresh({"api_key": "next"})
        assert (await handle.read())["api_key"] == "next"
        store.update_connection(UpdateConnection(
            second.revision, "c", "changed", "new", credential={"api_key": "other"},
        ))
        with pytest.raises(RuntimeError, match="unavailable"):
            await handle.read()
        assert (await store.credential_handle("c", "new").read())["api_key"] == "other"


@pytest.mark.asyncio
async def test_replace_unlink_and_schema_change(tmp_path: Path):
    path, other = tmp_path / "models.db", tmp_path / "other.db"
    for file, name in ((path, "first"), (other, "second")):
        registry(file, name).close()
        with closing(sqlite3.connect(file)) as db:
            db.execute("PRAGMA journal_mode=DELETE")
    with closing(ModelsStore(path, tmp_path, writable=False)) as store:
        handle = store.credential_handle("c", "a")
        assert (await handle.read())["api_key"] == "first"
        other.replace(path)
        assert (await handle.read())["api_key"] == "second"
        assert store.read_snapshot()
        with closing(sqlite3.connect(path)) as db:
            db.execute("DROP TABLE model_role_bindings")
        with pytest.raises(RuntimeError, match="incomplete"):
            store.read_snapshot()
        path.unlink()
        assert store.read_snapshot() is None
        with pytest.raises(RuntimeError, match="does not exist"):
            await handle.read()


@pytest.mark.asyncio
async def test_commit_during_snapshot_decode(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    path = tmp_path / "models.db"
    with closing(registry(path, "before")) as store, closing(sqlite3.connect(path)) as db:
        handle = store.credential_handle("c", "a")
        ready, release = threading.Event(), threading.Event()
        decode = store._read_snapshot

        def pause(connection: sqlite3.Connection):
            result = decode(connection)
            if ready.is_set():
                return result
            ready.set()
            assert release.wait(5)
            return result

        monkeypatch.setattr(store, "_read_snapshot", pause)
        pending = asyncio.create_task(asyncio.to_thread(store.read_snapshot))
        try:
            assert await asyncio.to_thread(ready.wait, 5)
            db.execute("UPDATE model_connections SET name='after', auth_payload=json_object('api_key','after')")
            assert (await handle.read())["api_key"] == "before"
            db.commit()
            assert (await handle.read())["api_key"] == "after"
            concurrent = store.read_snapshot()
            assert concurrent and concurrent.connections["c"].name == "after"
        finally:
            release.set()
        old = await pending
        assert old and old.connections["c"].name == "before"
        assert store.read_snapshot() == concurrent


@pytest.mark.asyncio
async def test_busy_version_check_yields_to_commit_and_restores_timeout(tmp_path: Path):
    """外部独占事务只能由当前事件循环提交，热读必须让出循环。"""
    path = tmp_path / "models.db"
    registry(path, "before").close()
    with closing(sqlite3.connect(path)) as db, closing(ModelsStore(path, tmp_path, writable=False)) as store:
        assert db.execute("PRAGMA journal_mode=DELETE").fetchone()[0] == "delete"
        handle = store.credential_handle("c", "a")
        assert (await handle.read())["api_key"] == "before"
        with store._reader.read() as reader:
            reader.execute("PRAGMA busy_timeout=1234")

        db.execute("BEGIN EXCLUSIVE")
        db.execute("UPDATE model_connections SET auth_payload=json_object('api_key','after')")
        commit = asyncio.get_running_loop().call_soon(db.commit)
        try:
            assert (await handle.read())["api_key"] == "after"
        finally:
            commit.cancel()
        with store._reader.read() as reader:
            assert reader.execute("PRAGMA busy_timeout").fetchone()[0] == 1234
        assert (await handle.read())["api_key"] == "after"
        with store._reader.read() as reader:
            assert reader.execute("PRAGMA busy_timeout").fetchone()[0] == 1234

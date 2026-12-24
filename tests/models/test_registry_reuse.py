"""同路径替换、同连接改表和跨线程读范围。"""
from contextlib import closing
from pathlib import Path
import sqlite3

import pytest

from plugins.models.settings import AddConnection
from plugins.models.store import ModelsStore


def create_registry(path: Path, name: str) -> None:
    with closing(ModelsStore(path, path.parent / "backups")) as store:
        store.initialize()
        store.add_connection(AddConnection(
            0, "c", name, "openai-compatible", "http://localhost", "a", {"api_key": "placeholder"},
        ))
    # 只读者保持旧 inode 打开时，两个文件不能共用 WAL 旁文件。
    with closing(sqlite3.connect(path)) as db:
        db.execute("PRAGMA journal_mode=DELETE")


def test_replacement_rechecks_equal_revision_and_schema_version(tmp_path: Path):
    path, replacement = tmp_path / "models.db", tmp_path / "other.db"
    with closing(ModelsStore(path, tmp_path, writable=False)) as store:
        assert store.read_snapshot() is None
        create_registry(path, "first")
        create_registry(replacement, "second")
        first = store.read_snapshot()
        assert first is not None and first.connections["c"].name == "first"
        assert store.read_call_usages([]) == {}
        with closing(sqlite3.connect(replacement)) as db:
            version = db.execute("PRAGMA schema_version").fetchone()[0]
            db.execute("ALTER TABLE model_calls ADD COLUMN unexpected TEXT")
            db.execute(f"PRAGMA schema_version={version}")
        replacement.replace(path)
        second = store.read_snapshot()
        assert second is not None and second.revision == first.revision
        assert second.connections["c"].name == "second"
        with pytest.raises(RuntimeError, match="unexpected"):
            store.read_call_usages([])


def test_external_schema_change_invalidates_warm_reader(tmp_path: Path):
    path = tmp_path / "models.db"
    create_registry(path, "first")
    with closing(ModelsStore(path, tmp_path, writable=False)) as store:
        assert store.read_call_usages([]) == {}
        with closing(sqlite3.connect(path)) as db:
            db.execute("ALTER TABLE model_calls ADD COLUMN unknown_field TEXT")
        with pytest.raises(RuntimeError, match="unknown_field"):
            store.read_call_usages([])

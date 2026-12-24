from collections.abc import Mapping
from contextlib import closing
import sqlite3

from plugins.content.plugin import check_text
from plugins.ledger.contract import ContentPart, Input
from plugins.ledger.log import MessageLog


def test_scan_observes_middle_rewrite_delete_and_append(tmp_path):
    path = tmp_path / "sessions.db"
    with closing(MessageLog(path)) as log:
        writer = log.writer("s", author="user", source="chat", body_types=(Input,), content={"text": check_text})
        for i in range(3):
            writer.append(str(i), Input((ContentPart("text", str(i)),)))
        reader = log.reader("s")
        old = reader.committed_snapshot()
        writer.append("3", Input(()))
        assert reader.snapshot(after_seq=0, through_seq=2) == tuple(old)[1:]
        assert reader.snapshot() == reader.read()
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("UPDATE messages SET body=(SELECT body FROM messages WHERE id='0') WHERE id='1'")
        assert reader.snapshot()[1].body == old[0].body != old[1].body
        newer = reader.committed_snapshot()
        assert not newer.extends(old)
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("DELETE FROM messages WHERE id='1'")
        assert [m.message_id for m in reader.snapshot()] == ["0", "2", "3"]
        assert len(newer) == 4


def test_scan_preserves_stored_key_order_for_local_tail(tmp_path):
    with closing(MessageLog(tmp_path / "sessions.db")) as log:
        writer = log.writer("s", author="user", source="chat", body_types=(Input,), content={},
                            message_metadata_keys=frozenset({"extra"}))
        writer.append("old", Input(()))
        reader = log.reader("s")
        prefix = reader.committed_snapshot()
        writer.append("new", Input(()), metadata={"extra": {"z": 1, "a": 2}})
        assert len(prefix) == 1
        extra = reader.snapshot()[-1].metadata["extra"]
        assert isinstance(extra, Mapping) and list(extra) == ["a", "z"]

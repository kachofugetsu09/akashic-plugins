from contextlib import closing
from pathlib import Path
import sqlite3

import pytest

from plugins.content.plugin import check_text
from plugins.ledger.contract import ContentPart, Control, Input, Output
from plugins.ledger.log import MessageLog


def test_input_head_tracks_latest_committed_source_row(tmp_path: Path):
    """Other sources do not hide input, but later output, control and rewrites do."""
    path = tmp_path / "sessions.db"
    with closing(MessageLog(path)) as log, closing(sqlite3.connect(path)) as db:
        reader = log.reader("s")
        assert reader.try_input_head("chat") is None
        inputs = log.writer("s", author="user", source="chat", body_types=(Input,), content={"text": check_text})
        other = log.writer("s", author="bot", source="other", body_types=(Output,), content={})
        first = inputs.append("i", Input((ContentPart("text", "x" * 100_000),)))
        other.append("answer", Output((), "complete"))
        assert reader.try_input_head("chat") == first.seq
        assert reader.try_input_head("other") is None
        assert log.reader("other").try_input_head("chat") is None
        with reader.read_snapshot():
            assert reader.try_input_head("chat") is None
        assert log.owner("test").transact(lambda _: reader.try_input_head("chat")) is None
        with log._probe_lock:
            assert reader.try_input_head("chat") is None

        # A rewrite leaves the source head unchanged. Its old type must not be reused.
        with db:
            db.execute("UPDATE messages SET body=(SELECT body FROM messages WHERE id='answer') WHERE id='i'")
        assert reader.head(source="chat") == first.seq
        assert reader.try_input_head("chat") is None
        last = inputs.append("new", Input(()))
        assert reader.try_input_head("chat") == last.seq
        controls = log.writer("s", author="app", source="chat", body_types=(Control,), content={})
        controls.append("stop", Control("pause", last.seq))
        assert reader.try_input_head("chat") is None
        with db:
            db.execute("DELETE FROM messages WHERE id='stop'")
        assert reader.try_input_head("chat") == last.seq


@pytest.mark.parametrize("index", ["message_source_seq", "message_source_kind_seq"])
def test_input_head_skips_legacy_database_without_both_indexes(tmp_path: Path, index: str):
    path = tmp_path / "sessions.db"
    with closing(MessageLog(path)) as log:
        log.writer("s", author="user", source="chat", body_types=(Input,), content={}).append("i", Input(()))
    with closing(sqlite3.connect(path)) as db:
        db.execute(f"DROP INDEX {index}")
    with closing(MessageLog(path)) as log:
        reader = log.reader("s")
        assert reader.try_input_head("chat") is None
        assert reader.head(source="chat") == 0

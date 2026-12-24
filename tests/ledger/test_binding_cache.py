from contextlib import closing
import json
import sqlite3

import pytest

from core.common.frozen_json import freeze_json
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

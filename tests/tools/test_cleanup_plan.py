"""工具清理只读取本来源，按 abandon 划分 owner 和释放范围。"""
from contextlib import closing

from plugins.ledger.contract import CallRef, Control, Output, ToolCall
from plugins.ledger.log import MessageLog
from plugins.tools.cleanup import _plan


def test_cleanup_uses_prior_abandon_and_stops_at_first_covered_boundary(tmp_path, monkeypatch):
    with closing(MessageLog(tmp_path / "sessions.db")) as log:
        log.save_binding("tool", {"target": "example"})
        source = "job:1"
        reader = log.reader("s").incremental()
        own, other = (log.writer("s", author="app", source=name, body_types=(Control, Output),
                                 content={}, check_call=lambda call: None) for name in (source, "job:2"))
        calls = Output((ToolCall("tool", {}), ToolCall("tool", {})), "continue")
        old = own.append("old", calls)
        boundary = own.append("prior", Control("abandon", old.seq))
        own.append("pause", Control("pause", boundary.seq))
        current = own.append("calls", calls)
        foreign = other.append("other", calls)
        other.append("other-stop", Control("abandon", foreign.seq))
        own.append("outside", calls)
        own.append("stop", Control("abandon", current.seq))
        own.append("later", calls)

        decoded = []
        decode = log._decode

        def observe(row, *, cache=True):
            decoded.append(row["id"])
            return decode(row, cache=cache)

        monkeypatch.setattr(log, "_decode", observe)
        plan = _plan(reader, source, current.seq)
        assert plan.abandoned and plan.end == current.seq
        assert plan.calls == tuple((CallRef("calls", i), "tool", "prior") for i in (0, 1))
        assert set(decoded).isdisjoint({"old", "pause", "other", "other-stop"})
        full = _plan(reader, source, 0)
        assert full.end == old.seq
        assert full.calls == tuple((CallRef("old", i), "tool", None) for i in (0, 1))
        assert set(decoded).isdisjoint({"other", "other-stop"})


def test_delayed_abandon_changes_partition_without_stopping_current_program(tmp_path):
    with closing(MessageLog(tmp_path / "sessions.db")) as log:
        log.save_binding("tool", {"target": "example"})
        writer = log.writer("s", author="app", source="job:1", body_types=(Control, Output),
                            content={}, check_call=lambda call: None)
        call = Output((ToolCall("tool", {}),), "continue")
        old = writer.append("old", call)
        first = writer.append("first", call)
        writer.append("late", Control("abandon", old.seq))
        last = writer.append("last", call)
        plan = _plan(log.reader("s"), "job:1", first.seq)
        assert not plan.abandoned and plan.end == last.seq
        assert plan.calls == ((CallRef("first", 0), "tool", None), (CallRef("last", 0), "tool", "late"))

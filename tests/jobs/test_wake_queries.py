"""唤醒恢复与回传只取指定前缀内需要的同源记录。"""
from contextlib import closing

import pytest

from plugins.jobs.plugin import _finished_wake, _latest_user_input
from plugins.ledger.contract import Control, Input, Output
from plugins.ledger.log import MessageLog


def test_latest_user_skips_automatic_inputs_and_respects_prefix(tmp_path):
    with closing(MessageLog(tmp_path / "sessions.db")) as log:
        reader = log.reader("s")
        user, goal = (log.writer("s", author=author, source="conversation", body_types=(Input,), content={})
                      for author in ("user", "goal"))
        first = goal.append("auto", Input(()))
        requested = user.append("user", Input(()))
        goal.append("auto-1", Input(()))
        last = goal.append("auto-2", Input(()))
        newer = user.append("later", Input(()))
        assert _latest_user_input(reader, first.seq) is None
        assert _latest_user_input(reader, last.seq) == requested
        assert _latest_user_input(reader, newer.seq) == newer


@pytest.mark.asyncio
async def test_latest_wake_terminal_wins_across_output_and_failure(tmp_path):
    with closing(MessageLog(tmp_path / "sessions.db")) as log:
        reader = log.reader("s")
        source = "job:1"
        output = log.writer("s", author="assistant", source=source, body_types=(Output,), content={})
        control = log.writer("s", author="app", source=source, body_types=(Control,), content={})
        partial = output.append("partial", Output((), "continue"))
        control.append("abandon", Control("abandon", partial.seq))
        assert await _finished_wake(reader, source) is None
        quiet = output.append("quiet", Output((), "quiet"))
        assert await _finished_wake(reader, source) == quiet
        failed = control.append("failure", Control("failure", quiet.seq, "error"))
        control.append("paused", Control("pause", failed.seq))
        assert await _finished_wake(reader, source) == failed
        done = output.append("final", Output((), "complete"))
        output.append("more", Output((), "continue"))
        assert await _finished_wake(reader, source) == done
        assert await _finished_wake(reader, "job:2") is None

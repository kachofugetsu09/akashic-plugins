"""来源接纳与真实写入、旧任务清理交错时仍以持久边界为准。"""
import asyncio
from contextlib import closing
from pathlib import Path
import sqlite3

import pytest

from plugins.ledger.contract import Input, Output
from plugins.ledger.log import MessageLog
from tests.support.worker_gate import WorkerGate, loop_turn
from tests.test_conversation_source import source


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal", [False, True])
async def test_start_during_cleanup(tmp_path: Path, terminal: bool):
    """有终态时允许接替，普通撤权期间则可继续接收输入。"""
    entered, cleaning, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    starts: list[int] = []

    async def run(task, reader, output):
        starts.append(task.boundary_hint)
        if len(starts) == 1:
            if terminal:
                await output.append_async("answer", Output((), "complete"))
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                cleaning.set()
                await release.wait()

    async with source(tmp_path, run) as (session, _, _, program), asyncio.timeout(5):
        try:
            first = await session.accept("first", Input(()))
            old = await session.start(program)
            await entered.wait()
            latest = await session.accept("second", Input(()))
            await cleaning.wait()
            replacement = asyncio.create_task(session.start(program))
            if not terminal:
                await loop_turn()
                latest = await session.accept("third", Input(()))
                assert not replacement.done()
                release.set()
            new = await replacement
            assert new is not None
            await new.join()
            assert starts == [first.seq, latest.seq]
            assert old.superseded is terminal and old.done is not terminal
        finally:
            release.set()


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy", [True, False])
async def test_external_terminal_wins_during_admission(tmp_path: Path, monkeypatch, legacy):
    """旧快照返回前外部提交终态；另一写锁仍在时也能重读并拒绝过时启动。"""
    gate = WorkerGate()

    async def run(task, reader, output):
        pytest.fail("外部提交的终态已关闭该输入")

    path = tmp_path / "sessions.db"
    async with source(tmp_path, run) as (session, log, _, program), asyncio.timeout(5):
        await session.accept("first", Input(()))
        reader = type(log.reader("s"))
        # 旧代没有探测接口，新代无法立即确认时也走同一 worker。
        if legacy:
            monkeypatch.delattr(reader, "try_input_head", raising=False)
        else:
            monkeypatch.setattr(reader, "try_input_head", lambda self, source: None, raising=False)
        latest = reader.latest_input_seq

        def pause(snapshot, source, *, through_seq):
            value = latest(snapshot, source, through_seq=through_seq)
            if not gate.release.is_set():
                gate.stop()
            return value

        monkeypatch.setattr(reader, "latest_input_seq", pause)
        with closing(MessageLog(path)) as peer, closing(sqlite3.connect(path)) as lock:
            job = asyncio.create_task(session.start(program))
            try:
                await gate.wait(job)
                writer = peer.writer("s", source="conversation", author="assistant",
                                     body_types=(Output,), content={})
                await writer.append_async("external", Output((), "complete"))
                lock.execute("BEGIN IMMEDIATE")
                await loop_turn()
                gate.release.set()
                assert await job is None
            finally:
                gate.release.set()
                await asyncio.gather(job, return_exceptions=True)

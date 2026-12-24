"""接纳优化仍保留重放、消息冲突和排空期间的准入限制。"""
import asyncio
from pathlib import Path

import pytest

from agent.plugin_composition.tasks import RestartGate, Task, Tasks
from agent.restart import RestartPendingError
from plugins.ledger.contract import ContentPart, ContentReferences, Control, Input, MessageConflict, MessageReader, Output
from plugins.ledger.log import MessageLog
from plugins.sources.contract import SourceBusy
from plugins.sources.session import SourceSession


@pytest.mark.asyncio
async def test_replay_during_busy_and_closed_admission(tmp_path: Path):
    log = MessageLog(tmp_path / "sessions.db")
    tasks = Tasks()
    gate = RestartGate(boot_id="test", supervised=False)
    reader = log.reader("s")
    inputs = log.writer("s", author="user", source="conversation", body_types=(Input,),
                        content={"text": lambda part: ContentReferences()})
    controls = log.writer("s", author="app", source="conversation", body_types=(Control,), content={})
    session = SourceSession(reader=reader, inputs=inputs, controls=controls, tasks=tasks, restart_gate=gate)
    release = asyncio.Event()

    async def hold(task: Task, reader: MessageReader, source: str):
        _ = await release.wait()

    try:
        first = await session.accept("input", Input(()))
        task = await session.start(hold)
        assert task is not None and task.boundary_hint == first.seq
        assert await session.accept("input", Input(()), when_idle=True) == first
        with pytest.raises(SourceBusy):
            _ = await session.accept("busy", Input(()), when_idle=True)
        gate.close()
        assert await session.accept("input", Input(())) == first
        with pytest.raises(MessageConflict):
            _ = await session.accept("input", Input((ContentPart("text", "changed"),)))
        with pytest.raises(RestartPendingError):
            _ = await session.accept("new", Input(()))
        assert task.active and reader.snapshot() == (first,)
        release.set()
        _ = await task.join()
    finally:
        release.set()
        await tasks.close()
        log.close()


@pytest.mark.asyncio
async def test_input_after_terminal_starts_while_first_task_drains(tmp_path: Path):
    """同一来源先写终态再进新输入，旧 Task 必须物理排空但不能挡住下一轮。"""
    from agent.plugin_composition import CompositionRoot, Context, PluginRuntime
    from plugins.ledger.contract import MESSAGE_WRITERS
    from plugins.ledger.services import MessageWriters
    from plugins.reply.follow import follow
    from plugins.sources.contract import SOURCES_V5
    from plugins.sources.plugin import apply

    root = CompositionRoot("source-handoff")
    log = MessageLog(tmp_path / "sessions.db")
    tasks = Tasks()
    terminal, next_turn, release, drained = (asyncio.Event() for _ in range(4))
    boundaries: list[int] = []

    def runtime(name: str):
        return PluginRuntime(name, "1", tmp_path, tmp_path, tmp_path, {})

    def writer(author: str, body: type[Input] | type[Control] | type[Output]):
        return log.writer("s", author=author, source="chat", body_types=(body,), content={})

    session = SourceSession(reader=log.reader("s"), inputs=writer("user", Input),
                            controls=writer("app", Control), tasks=tasks)
    outputs = writer("assistant", Output)

    async def register(ctx: Context):
        _ = await ctx.require(SOURCES_V5).register(
            ctx, name="chat", open=lambda key: session,
            needs_reply=lambda reader: session.needs_reply(reader, "chat"),
        )

    async def program(task: Task, reader: MessageReader, source: str):
        boundaries.append(task.boundary_hint)
        _ = await outputs.append_async(f"answer{len(boundaries)}", Output((), "complete"),
                                   expected_source_head=task.boundary_hint)
        if len(boundaries) == 1:
            terminal.set()
            try:
                _ = await asyncio.Event().wait()
            finally:
                _ = await release.wait()
                drained.set()
        else:
            next_turn.set()

    async def reply(ctx: Context):
        _ = await ctx.spawn(follow(ctx, log.catalog(), ctx.require(SOURCES_V5), program), name="follow")

    try:
        _ = await root.context.provide(MESSAGE_WRITERS, MessageWriters(log))
        _ = await root.mount(apply, name="sources", inject=(MESSAGE_WRITERS,), runtime=runtime("sources"))
        _ = await root.mount(register, name="chat", inject=(SOURCES_V5,), runtime=runtime("chat"))
        _ = await root.mount(reply, name="reply", inject=(SOURCES_V5,), runtime=runtime("reply"))
        async with asyncio.timeout(5):
            first = await session.accept("first", Input(()))
            _ = await terminal.wait()
            second = await session.accept("second", Input(()))
            _ = await next_turn.wait()
            assert boundaries == [first.seq, second.seq]
            assert not drained.is_set()
            release.set()
            _ = await drained.wait()
    finally:
        release.set()
        await root.dispose()
        await tasks.close()
        log.close()

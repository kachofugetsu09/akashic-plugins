"""冷历史和大输入不能占用事件循环。"""
import asyncio
from pathlib import Path

import pytest

from plugins.context.plugin import ContextBuilder
from plugins.ledger.contract import ContentPart, Input
from plugins.models.contract import LLMResponse
from tests.support.message_react import runtime
from tests.support.worker_gate import WorkerGate, loop_turn


@pytest.mark.asyncio
@pytest.mark.parametrize(("count", "text"), [(500, "hello"), (1, "x" * 100_000)], ids=["history", "long-text"])
async def test_build_keeps_heartbeat_and_drains_on_cancel(tmp_path: Path, monkeypatch, count, text):
    """在真实组装入口暂停 worker，取消后也必须等它退出。"""
    gate = WorkerGate()
    build = ContextBuilder.build_attempt

    def paused(builder, snapshot, **kwargs):
        assert len(snapshot) == count
        gate.stop()
        return build(builder, snapshot, **kwargs)

    async def complete(request) -> LLMResponse:
        pytest.fail("取消后不能发起模型请求")

    monkeypatch.setattr(ContextBuilder, "build_attempt", paused)
    async with runtime(tmp_path, complete, None) as (session, _, _, run), asyncio.timeout(10):
        for index in range(count):
            await session.accept(str(index), Input((ContentPart("text", text),)))
        task = await session.start(run)
        assert task is not None
        joining = asyncio.create_task(task.join())
        try:
            await gate.wait(joining)
            task.cancel()
            await loop_turn()
            assert not task.done
            gate.release.set()
            with pytest.raises(asyncio.CancelledError):
                await joining
        finally:
            gate.release.set()
            await asyncio.gather(joining, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("menu", ["legacy", "lazy", "ready", "long", "wide", "many", "large"])
async def test_preloaded_input_respects_schema_owner(tmp_path: Path, monkeypatch, menu):
    """只有首步材料和菜单都能直接使用时才在 loop 组装。"""
    import threading
    from tests.support import message_react

    main = threading.get_ident()
    builds = []
    requests = []
    build = ContextBuilder.build_attempt
    react = message_react.react

    def record(builder, snapshot, **kwargs):
        builds.append(threading.get_ident())
        return build(builder, snapshot, **kwargs)

    async def preload(reader, writer, **options):
        tools = options["tools"]
        schemas = tools.schemas
        if menu == "wide":
            schemas = ({**schemas[0], "enum": tuple(range(600))},)
        elif menu == "many":
            schemas = schemas * 17
        elif menu == "large":
            schemas = ({**schemas[0], "description": "x" * 100_000},)

        def lazy(self):
            assert threading.get_ident() != main
            return schemas

        monkeypatch.setattr(type(tools), "schemas", property(lazy))
        if menu == "legacy":
            # Hide any method inherited from a newer base menu.
            monkeypatch.delattr(message_react.ToolMenu, "try_schemas", raising=False)
        else:
            monkeypatch.setattr(type(tools), "try_schemas",
                                lambda self: None if menu == "lazy" else schemas, raising=False)
        return await react(reader, writer, initial_snapshot=await reader.committed_window_async(None), **options)

    async def complete(request):
        requests.append(request)
        return LLMResponse("done")

    monkeypatch.setattr(ContextBuilder, "build_attempt", record)
    monkeypatch.setattr(message_react, "react", preload)
    async with runtime(tmp_path, complete, None) as (session, _, _, run):
        text = "x" * 100_000 if menu == "long" else "hello"
        await session.accept("first", Input((ContentPart("text", text),)))
        task = await session.start(run)
        assert task is not None
        await task.join()
        assert len(builds) == len(requests) == 1
        assert (builds[0] == main) is (menu == "ready")
        assert requests[0].tools[0]["function"]["name"] == "example"

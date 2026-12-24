"""真实注册、调用许可和 SQLite 归档下的动态发送者绑定。"""
from collections.abc import AsyncGenerator, Mapping
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

from agent.plugin_composition import CompositionError, CompositionRoot, Context, PluginRuntime, ServiceKey
from plugins.delivery.contract import Sender
from plugins.delivery.senders import DELIVERY_SENDERS, Senders
from plugins.ledger.bindings import Bindings
from plugins.ledger.log import MessageLog


@pytest.mark.asyncio
async def test_binding_follows_registration_ledger_and_dynamic_origins(tmp_path: Path):
    root = CompositionRoot("sender-bindings")
    log = MessageLog(tmp_path / "messages.db")
    other = MessageLog(tmp_path / "other.db")
    contexts: dict[str, Context] = {}
    dependency = ServiceKey[object]("sender.resources")
    reads = 0

    def contributors() -> tuple[Context, ...]:
        """只有第二次绑定需要额外来源，重复取值会把它归到错误的消息。"""
        nonlocal reads
        reads += 1
        return (contexts["extra"],) if reads == 2 else ()

    def runtime(name: str, generation: str = "1"):
        return PluginRuntime(name, generation, tmp_path, tmp_path, tmp_path, {})

    async def provider(ctx: Context):
        contexts["delivery"] = ctx
        _ = await ctx.provide(DELIVERY_SENDERS, Senders(ctx))
        _ = await ctx.provide(dependency, object(), binding_contributors=contributors)

    @asynccontextmanager
    async def unused() -> AsyncGenerator[Sender]:
        pytest.fail("归档不得打开发送资源")
        yield

    async def register(ctx: Context):
        _ = await ctx.require(DELIVERY_SENDERS).register(ctx, name="test", idempotent=True, open=unused)

    async def remember(ctx: Context):
        contexts[ctx.runtime.plugin_id] = ctx

    async def mount_sender(generation: str):
        return await root.mount(register, name="sender", runtime=runtime("sender", generation),
                                inject=(DELIVERY_SENDERS, dependency))

    try:
        _ = await root.mount(provider, name="delivery", runtime=runtime("delivery"))
        _ = await root.mount(remember, name="extra", runtime=runtime("extra"))
        _ = await root.mount(remember, name="consumer", runtime=runtime("consumer"), inject=(DELIVERY_SENDERS,))
        sender = await mount_sender("1")
        consumer = contexts["consumer"]
        registry = consumer.require(DELIVERY_SENDERS)
        bindings = Bindings(log, contexts["delivery"])
        async with consumer.runtime_scope():
            first = registry.bind("test", bindings)
            second = registry.bind("test", bindings)
            assert reads == 2
            assert first != second
            origins = log.read_binding(first)["origins"]
            assert isinstance(origins, Mapping) and "extra" not in origins
            origins = log.read_binding(second)["origins"]
            assert isinstance(origins, Mapping) and origins["extra"] == "1"
            assert registry.bind_all(bindings) == {"test": first}
            assert registry.bind("test", bindings) == first
            assert reads == 4
            assert registry.bind("test", Bindings(other, contexts["delivery"])) == first
            assert other.read_binding(first) == log.read_binding(first)
            assert reads == 5
        with pytest.raises(CompositionError) as denied:
            _ = registry.bind("test", bindings)
        assert denied.value.code == "OWNER_CALL_CONTEXT"
        await sender.dispose()
        async with consumer.runtime_scope():
            with pytest.raises(KeyError):
                _ = registry.bind("test", bindings)
        _ = await mount_sender("2")
        async with consumer.runtime_scope():
            reloaded = registry.bind("test", bindings)
            assert reloaded != first
            assert reads == 6
            origins = log.read_binding(reloaded)["origins"]
            assert isinstance(origins, Mapping) and origins["sender"] == "2"
    finally:
        await root.dispose()
        other.close()
        log.close()

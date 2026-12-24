"""用真实注册表改变 spawn 的动态来源、工具状态和发送者。"""
from collections.abc import Mapping
from contextlib import asynccontextmanager, closing

import pytest

from agent.plugin_composition import CompositionRoot, Context, PluginRuntime
from agent.plugin_composition.tasks import TASKS, PluginTasks
from plugins.delivery.senders import DELIVERY_SENDERS, Senders
from plugins.ledger.bindings import Bindings
from plugins.ledger.contract import BINDINGS, OWNER_STATE
from plugins.ledger.log import MessageLog
from plugins.ledger.services import OwnerState
from plugins.subagent import plugin
from plugins.tools.contract import ALL_TOOLS, TOOLS
from plugins.tools.plugin import ToolCatalog


@pytest.mark.asyncio
async def test_spawn_rechecks_current_bindings(tmp_path):
    root = CompositionRoot("spawn-bindings")
    tasks = PluginTasks()
    extra: list[Context] = []
    state: dict[str, object] = {"choice": "a"}

    @asynccontextmanager
    async def unopened(*args):
        raise AssertionError("绑定不能打开工具或发送器")
        yield

    async def tools(ctx):
        catalog = ToolCatalog(ctx, ctx.require(TASKS).open(ctx))
        await ctx.provide(TOOLS, catalog, binding_contributors=lambda: tuple(extra))
        await ctx.provide(ALL_TOOLS, catalog._all_view)

    async def register(ctx):
        catalog = ctx.require(TOOLS)
        await catalog.register(ctx, name="plain", description="plain", parameters={"type": "object"}, open=unopened)
        await catalog.register(ctx, name="stateful", description="dynamic", parameters={"type": "object"},
                               open=unopened, capture=lambda options: state)

    async def sender(ctx):
        await ctx.require(DELIVERY_SENDERS).register(ctx, name="out", idempotent=True, open=unopened)

    async def provide_senders(ctx):
        await ctx.provide(DELIVERY_SENDERS, Senders(ctx))

    async def contribute(ctx):
        extra.append(ctx)

    async def mount(apply, name, inject=(), generation="1"):
        runtime = PluginRuntime(name, name + generation, tmp_path, tmp_path / name, tmp_path, {})
        return await root.mount(apply, name=name, inject=inject, runtime=runtime)

    with closing(MessageLog(tmp_path / "sessions.db")) as log:
        try:
            bindings = Bindings(log, root.context)
            await root.context.provide(TASKS, tasks)
            await root.context.provide(BINDINGS, bindings)
            await root.context.provide(OWNER_STATE, OwnerState(log))
            await mount(tools, "tools", (TASKS,))
            await mount(provide_senders, "delivery")
            old_tools = await mount(register, "examples", (TOOLS,))
            old_sender = await mount(sender, "sender", (DELIVERY_SENDERS,))
            await mount(plugin.apply, "subagent", (TOOLS, ALL_TOOLS, BINDINGS, DELIVERY_SENDERS, OWNER_STATE))
            catalog = root.context.require(TOOLS)
            ref = root.context.require(ALL_TOOLS)().select("spawn")

            async def selection():
                identity = await catalog.bind_scoped(ref, bindings)
                result = bindings.describe(identity, TOOLS)["state"]
                assert isinstance(result, Mapping)
                return result

            first = await selection()
            assert await selection() == first
            assert set(first["tools"]) == {"plain", "stateful"}
            state["choice"] = "b"
            changed = await selection()
            assert changed["tools"]["stateful"] != first["tools"]["stateful"]
            assert changed["tools"]["plain"] == first["tools"]["plain"]
            # Python equality alone would merge these distinct JSON descriptors.
            variants = []
            for value in (True, 1, 1.0, -0.0, 0.0, {"v": True}, {"v": 1}):
                state["choice"] = value
                variants.append((await selection())["tools"]["stateful"])
            assert len(set(variants)) == len(variants)
            state["choice"] = "b"
            await old_sender.dispose()
            await mount(sender, "sender", (DELIVERY_SENDERS,), generation="2")
            replaced = await selection()
            assert replaced["senders"]["out"] != changed["senders"]["out"]
            assert replaced["tools"] == changed["tools"]
            await old_tools.dispose()
            assert (await selection())["tools"] == {}
            await mount(register, "examples", (TOOLS,), generation="2")
            registered = await selection()
            assert registered["tools"]["plain"] != replaced["tools"]["plain"]
            assert registered["senders"] == replaced["senders"]
            await mount(contribute, "extra")
            assert (await selection())["tools"]["plain"] != registered["tools"]["plain"]
            with pytest.raises(ValueError, match="不接收"):
                await catalog.bind_scoped(ref, bindings, configuration={"unexpected": True})
        finally:
            await tasks.close()
            await root.dispose()

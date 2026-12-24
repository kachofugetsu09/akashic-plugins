from contextlib import asynccontextmanager, closing

import pytest

from agent.plugin_composition import CompositionRoot, PluginRuntime
from agent.plugin_composition.tasks import TASKS, PluginTasks
from plugins.ledger.bindings import Bindings
from plugins.ledger.log import MessageLog
from plugins.tools.contract import TOOLS
from plugins.tools.plugin import ToolCatalog


@pytest.mark.asyncio
async def test_same_description_after_reload_requires_current_registration(tmp_path):
    """真实 Root 中替换同名注册，旧引用失效，新绑定记录新的贡献者代次。"""
    root = CompositionRoot("catalog-test")
    tasks = PluginTasks()
    await root.context.provide(TASKS, tasks)

    async def tools(ctx):
        await ctx.provide(TOOLS, ToolCatalog(ctx, ctx.require(TASKS).open(ctx)))

    @asynccontextmanager
    async def target(state):
        raise AssertionError("绑定不应打开工具")
        yield

    async def register(ctx):
        await ctx.require(TOOLS).register(
            ctx, name="example", description="same", parameters={"type": "object"}, open=target,
        )

    def runtime(name, version):
        return PluginRuntime(name, version, tmp_path, tmp_path / name, tmp_path / "workspace", {})

    with closing(MessageLog(tmp_path / "sessions.db")) as log:
        try:
            await root.mount(tools, name="tools", inject=(TASKS,), runtime=runtime("tools", "tools:1"))
            catalog = root.context.require(TOOLS)
            first = await root.mount(register, name="example", inject=(TOOLS,), runtime=runtime("example", "v1"))
            ref = catalog._all_view().select("example")
            bindings = Bindings(log, root.context)
            old = await catalog.bind_scoped(ref, bindings)
            assert await catalog.bind_scoped(ref, bindings) == old
            await first.dispose()
            await root.mount(register, name="example", inject=(TOOLS,), runtime=runtime("example", "v2"))
            current = catalog._all_view().select("example")
            assert current is not ref
            with pytest.raises(RuntimeError, match="已经失效"):
                await catalog.bind_scoped(ref, bindings)
            new = await catalog.bind_scoped(current, bindings)
            assert old != new
            assert bindings.describe(old, TOOLS) == bindings.describe(new, TOOLS)
        finally:
            await tasks.close()
            await root.dispose()

from contextlib import asynccontextmanager, closing

import pytest

from agent.plugin_composition import CompositionRoot, PluginRuntime
from agent.plugin_composition.tasks import TASKS, PluginTasks
from plugins.ledger.bindings import Bindings
from plugins.ledger.log import MessageLog
from plugins.tool_search import plugin
from plugins.tools.contract import TOOL_LOADING_PRESENTATION, TOOLS
from plugins.tools.plugin import ToolCatalog


@pytest.mark.asyncio
async def test_same_size_grants_keep_separate_loader_state(tmp_path):
    root = CompositionRoot("loading-grants")
    tasks = PluginTasks()
    refs = []

    @asynccontextmanager
    async def unopened(state):
        raise AssertionError("绑定不能打开工具")
        yield

    async def tools(ctx):
        await ctx.provide(TOOLS, ToolCatalog(ctx, ctx.require(TASKS).open(ctx)))

    async def register(ctx):
        for name in ("first", "second"):
            refs.append(await ctx.require(TOOLS).register(
                ctx, name=name, description=name, parameters={"type": "object"}, open=unopened,
            ))

    def runtime(name):
        return PluginRuntime(name, name + "-v1", tmp_path, tmp_path / name, tmp_path, {})

    with closing(MessageLog(tmp_path / "sessions.db")) as log:
        try:
            await root.context.provide(TASKS, tasks)
            await root.mount(tools, name="tools", runtime=runtime("tools"), inject=(TASKS,))
            await root.mount(register, name="examples", runtime=runtime("examples"), inject=(TOOLS,))
            await root.mount(plugin.apply, name="tool_search", runtime=runtime("tool_search"), inject=plugin.inject)
            catalog = root.context.require(TOOLS)
            present = root.context.require(TOOL_LOADING_PRESENTATION)
            bindings = Bindings(log, root.context)
            ids = []
            for ref in (refs[0], refs[0], refs[1]):
                view, presentation = present(catalog.view(ref))
                loader = view.select("load_tools")
                identity = await catalog.bind_scoped(
                    loader, bindings, configuration=presentation.configuration("load_tools"),
                )
                ids.append(identity)
                async with catalog.open(bindings.describe(identity, TOOLS)) as tool:
                    result = await tool.invoke("load", {"plugin": "examples"})
                    assert result.outcome == "success"
                    assert f'"name": "{ref.name}"' in str(result.parts[0].value)
                with pytest.raises(TypeError):
                    presentation.schemas[-1]["function"]["parameters"]["type"] = "changed"
            assert ids[0] == ids[1] != ids[2]
            with pytest.raises(ValueError, match="固定目录"):
                await catalog.bind_scoped(loader, bindings, configuration={"groups": "invalid"})
        finally:
            await tasks.close()
            await root.dispose()

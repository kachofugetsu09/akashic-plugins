from unittest.mock import AsyncMock

import pytest

from agent.plugin_composition import CompositionRoot, PluginRuntime
from agent.plugin_composition.tasks import TASKS, PluginTasks
from plugins.models.contract import ToolCall
from plugins.tool_search import plugin as search
from plugins.tools.contract import TOOL_LOADING_PRESENTATION, TOOLS
from plugins.tools.plugin import ToolCatalog
from plugins.vision import plugin as vision


@pytest.mark.asyncio
async def test_vision_is_discoverable_but_not_a_direct_tool(tmp_path, monkeypatch):
    root = CompositionRoot("vision-loading")
    tasks = PluginTasks()
    monkeypatch.setattr(vision, "mount_settings", AsyncMock())

    async def tools(ctx):
        await ctx.provide(TOOLS, ToolCatalog(ctx, ctx.require(TASKS).open(ctx)))

    def runtime(name):
        return PluginRuntime(name, name + "-v1", tmp_path, tmp_path / name, tmp_path, {})

    try:
        await root.context.provide(TASKS, tasks)
        await root.mount(tools, name="tools", runtime=runtime("tools"), inject=(TASKS,))
        await root.mount(vision.apply, name="vision", runtime=runtime("vision"), inject=(TOOLS,))
        await root.mount(search.apply, name="tool_search", runtime=runtime("tool_search"), inject=search.inject)
        catalog = root.context.require(TOOLS)
        name = "read_image_vision"
        ref = catalog._all_view().select(name)
        _, menu = root.context.require(TOOL_LOADING_PRESENTATION)(catalog.view(ref))
        assert name not in {schema["function"]["name"] for schema in menu.schemas}
        assert "vision" in menu.system_prompt and "read_file" in menu.system_prompt
        args = {"path": "a.png", "prompt": "读出数字"}
        assert isinstance(menu.decode(ToolCall("1", name, args)), str)
        assert menu.decode(ToolCall("2", "tool_call", {"name": name, "arguments": args})) == (name, args)
    finally:
        await tasks.close()
        await root.dispose()

"""侧栏人体工学：把 #2330 的侧栏调整做成 Core 毛坯页（/basic）的叠加包，只依赖宿主接口 basic.v1。"""

from __future__ import annotations

from agent.plugin_composition import Context
from plugins.ui.contract import UI_SLOTS, PluginUiDefinition

api_version = 3
name = "sidebar_ergonomics"
version = "0.1.0"
desc = "侧栏人体工学：顶部减密、放大镜搜索会话（⌘K）、磁吸拖拽收起"
inject = (UI_SLOTS,)


async def apply(ctx: Context) -> None:
    # 叠加包没有服务端查询，只登记毛坯页插槽 basic.overlay 下的前端模块。
    async def query(
        method: str,
        payload: dict[str, object],
        *,
        session_id: str | None = None,
        turn_id: str | None = None,
    ) -> dict[str, object]:
        del method, payload, session_id, turn_id
        return {}

    _ = await ctx.require(UI_SLOTS).register_plugin_ui(
        ctx,
        PluginUiDefinition(module="plugin_ui.js", slots=("basic.overlay",)),
        query=query,
    )

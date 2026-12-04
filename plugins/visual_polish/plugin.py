"""满配聊天页视觉收口（#2339）：只用一张样式表和一小段测量脚本覆盖宿主样式，不改 Core，装卸即热生效。"""

from __future__ import annotations

from agent.plugin_composition import Context
from plugins.ui.contract import UI_SLOTS, PluginUiDefinition

api_version = 3
name = "visual_polish"
version = "0.1.0"
desc = "满配聊天页视觉收口：插件面板收进侧栏、侧栏操作列对齐、图标描边统一、圆角与热区收口"
inject = (UI_SLOTS,)


async def apply(ctx: Context) -> None:
    # 没有服务端查询，只登记纯微内核前端模块与样式表。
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
        PluginUiDefinition(module="plugin_ui.js", stylesheet="plugin_ui.css", slots=(), client_kernel=True),
        query=query,
    )

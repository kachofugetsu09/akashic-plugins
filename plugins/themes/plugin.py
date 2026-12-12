"""官方扩展配色包：承接从 Core 迁出的五套配色与经典暖纸感配色。"""

from __future__ import annotations

from agent.plugin_composition import Context
from plugins.ui.contract import UI

api_version = 3
name = "themes"
version = "1.0.0"
desc = "官方扩展配色：暖纸·经典、赭墨、苔绿、石灰、雾蓝·铜与暮色·低对比"
author = "Akashic Core"
inject = (UI,)


async def apply(ctx: Context) -> None:
    registry = ctx.require(UI)
    # COMPAT_V3_BRIDGE 旧宿主仍可按普通模块加载完整配色。
    if hasattr(registry, "host_protocol_version"):
        _ = await registry.register(ctx, web="web_module.js", theme_only=True)
    else:
        _ = await registry.register(ctx, web="web_module.js")

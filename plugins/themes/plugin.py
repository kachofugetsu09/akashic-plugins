"""官方扩展配色包：承接从 Core 迁出的五套经典配色，并新增石板·纸墨（Paper & Ink）配色。"""

from __future__ import annotations

from agent.plugin_composition import Context
from plugins.ui.contract import UI

api_version = 3
name = "themes"
version = "1.0.0"
desc = "官方扩展配色：赭墨、苔绿、石灰、雾蓝·铜、暮色·低对比与石板·纸墨"
author = "Akashic Core"
inject = (UI,)


async def apply(ctx: Context) -> None:
    _ = await ctx.require(UI).register(ctx, web="web_module.js")

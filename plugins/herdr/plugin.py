"""Herdr 多机器 Agent 编排空间插件：聚合本机与 SSH 远端 Herdr，将多 Harness 渲染为统一纸墨界面。"""
from __future__ import annotations

from agent.plugin_composition import RUNTIME_STARTED, RUNTIME_STOPPING, Context
from pydantic import BaseModel, Field

from plugins.assets.contract import INSTALLED_ASSETS
from plugins.design.contract import DESIGN_BRIDGE
from plugins.host_execution.contract import PROCESS_STREAMS
from plugins.jobs.contract import JOB_NOTICES
from plugins.operations.contract import OPERATIONS_V1, QueryMirror, register_query_mirrors
from plugins.tools.contract import TOOLS
from plugins.ui.contract import UI, UI_SLOTS, PluginUiDefinition, PluginUiRpcInvalidRequest
from plugins.visuals.contract import VISUAL_RENDERER

from . import dashboard
from .contract import HERDR_SERVICE
from .operations import register_operations
from .service import HerdrService
from .tools import register_tools


class HerdrConfig(BaseModel):
    local_session: str = Field(default="default", description="本机 Herdr 会话名")
    local_socket: str = Field(default="", description="自定义本机 Herdr socket 路径（留空则按会话名解析）")


api_version = 3
name = "herdr"
version = "1.1.2"
desc = "多机器 Herdr 编排空间：直连本机与 SSH 远端 Herdr，将 Codex、Agy 等渲染为统一纸墨对话"
inject = ()


async def apply(ctx: Context) -> None:
    cfg = HerdrConfig.model_validate(ctx.config)
    service = HerdrService(ctx.data_root, local_session=cfg.local_session, local_socket=cfg.local_socket)
    _ = await ctx.provide(HERDR_SERVICE, service)
    _ = await ctx.effect(lambda: service.close, label="herdr-service")
    _ = await ctx.on(RUNTIME_STARTED, lambda _: service.start())
    _ = await ctx.on(RUNTIME_STOPPING, lambda _: service.close())

    async def attach_jobs(child: Context) -> None:
        service.watches.bind(child.require(JOB_NOTICES))
        _ = await child.effect(lambda: lambda: service.watches.bind(None), label="herdr-jobs-cleanup")

    _ = await ctx.inject(
        (INSTALLED_ASSETS,),
        lambda child: child.require(INSTALLED_ASSETS).register(child, "skills", "skills"),
        name="herdr-skills",
    )
    _ = await ctx.inject((JOB_NOTICES, HERDR_SERVICE), attach_jobs, name="herdr-jobs")
    _ = await ctx.inject((TOOLS, HERDR_SERVICE), lambda child: register_tools(child, service), name="herdr-tools")

    async def register_ui(child: Context) -> None:
        _ = await child.require(UI).register(
            child,
            web="web_module.js",
            dashboard=lambda: dashboard,
            requires=("shell.pages.v1",),
        )

    async def query(method: str, payload: dict[str, object], *,
                    session_id: str | None, turn_id: str | None) -> dict[str, object]:
        if method != "mentions.list" or payload:
            raise PluginUiRpcInvalidRequest("Herdr 提及只支持无参数读取")
        return {"items": await service.mentions()}

    async def register_cards(child: Context) -> None:
        _ = await child.require(UI_SLOTS).register_plugin_ui(
            child, PluginUiDefinition(module="plugin_ui.js", slots=("tool.summary", "composer.suggest")), query=query,
        )

    _ = await ctx.inject((UI_SLOTS,), register_cards, name="herdr-cards")

    async def attach_streams(child: Context) -> None:
        service.attach_process_streams(child, child.require(PROCESS_STREAMS))
        _ = await child.effect(lambda: service.detach_process_streams, label="herdr-host-streams-cleanup")

    async def attach_visuals(child: Context) -> None:
        service.attach_visual_renderer(child.require(VISUAL_RENDERER))
        _ = await child.effect(lambda: service.detach_visual_renderer, label="herdr-visuals-cleanup")

    async def attach_design(child: Context) -> None:
        service.attach_design_bridge(child.require(DESIGN_BRIDGE))
        _ = await child.effect(lambda: service.detach_design_bridge, label="herdr-design-cleanup")

    _ = await ctx.inject((PROCESS_STREAMS,), attach_streams, name="herdr-host-streams")
    _ = await ctx.inject((VISUAL_RENDERER,), attach_visuals, name="herdr-visuals")
    _ = await ctx.inject((DESIGN_BRIDGE,), attach_design, name="herdr-design")
    _ = await ctx.inject((UI, HERDR_SERVICE), register_ui, name="herdr-ui")

    async def register_ops(child: Context) -> None:
        await register_operations(child, service)
        await register_query_mirrors(child, child.require(OPERATIONS_V1), query=query, mirrors=(
            QueryMirror("mentions.list", ("herdr", "mentions"), "列出输入框可点名的 Herdr Agent"),
        ))

    _ = await ctx.inject((OPERATIONS_V1, HERDR_SERVICE), register_ops, name="herdr-operations")

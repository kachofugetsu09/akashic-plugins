"""Herdr 多机器 Agent 编排空间插件：聚合本机与 SSH 远端 Herdr，将多 Harness 渲染为统一纸墨界面。"""
from __future__ import annotations

from agent.plugin_composition import RUNTIME_STARTED, RUNTIME_STOPPING, Context
from pydantic import BaseModel, Field

from plugins.assets.contract import INSTALLED_ASSETS
from plugins.context.contract import MATERIALS_V4
from plugins.design.contract import DESIGN_BRIDGE
from plugins.host_execution.contract import PROCESS_STREAMS
from plugins.jobs.contract import JOB_NOTICES
from plugins.ledger.contract import Input, Message, is_user_input
from plugins.operations.contract import OPERATIONS_V1, QueryMirror, register_query_mirrors
from plugins.tools.contract import TOOLS
from plugins.ui.contract import UI, UI_SLOTS, PluginUiDefinition, PluginUiRpcInvalidRequest
from plugins.visuals.contract import VISUAL_RENDERER

from . import dashboard
from .contract import HERDR_SERVICE
from .operations import register_operations
from .protocol import PANE_MENTION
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


def mention_context(service: HerdrService, snapshot: tuple[Message, ...], source: str) -> dict[str, object]:
    """只说明当前用户输入里的成员地址，不从历史、工具结果或回调中重新点名。"""
    if source != "conversation":
        return {}
    current = next((m for m in reversed(snapshot) if m.source == source and isinstance(m.body, Input)), None)
    if current is None or not is_user_input(current):
        return {}
    assert isinstance(current.body, Input)
    targets = dict.fromkeys(
        token for part in current.body.parts if part.kind == "text" and isinstance(part.value, str)
        for token in PANE_MENTION.findall(part.value)
    )
    if not targets:
        return {}
    # 标题、分支和屏幕内容可能包含外部指令，仅提供点名地址和受限状态。
    statuses = {"working": "工作中", "done": "已回复", "blocked": "等待输入", "idle": "空闲"}
    cached = {"@" + row["token"]: statuses.get(row["status"], "状态未知") for row in service.cached_mentions()}
    lines = [f"{addr} {cached.get(addr, '未确认在场')}" for addr in targets]
    text = (
        "Herdr 成员快照（可能已变化）\n" + "\n".join(lines) +
        '\n点名仅定位成员。按用户意图用 load_tools(plugin="herdr")，将完整地址原样传给 pane_id。'
        "用 herdr_read 核对现场，地址失效时用 herdr_list 重新确认，勿按标题猜测。"
        "旁听用 herdr_follow，明确委托且空闲时用 herdr_send。watching=true 时等本会话回调，无需轮询。"
    )
    return {"reminders": ({"name": "herdr-members", "priority": 250, "text": text, "replay": False},)}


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

    async def attach_members(child: Context) -> None:
        async def prepare(snapshot: tuple[Message, ...], source: str) -> dict[str, object]:
            return mention_context(service, snapshot, source)

        _ = await child.require(MATERIALS_V4).register(child, name="herdr-members", kind="context", prepare=prepare)

    _ = await ctx.inject((MATERIALS_V4, TOOLS, HERDR_SERVICE), attach_members, name="herdr-members")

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

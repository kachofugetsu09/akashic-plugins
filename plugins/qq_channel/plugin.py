"""QQ 官方机器人（开放平台 WebSocket + OpenAPI）Akashic v3 渠道插件入口。

取代旧版 NapCat OneBot 协议，直接对接腾讯 QQ 开放平台官方机器人接口。
"""

from __future__ import annotations

from functools import partial
from typing import TYPE_CHECKING

from agent.plugin_composition import CREDENTIALS, Context
from agent.plugin_composition.plugin_config import PLUGIN_CONFIG
from agent.plugin_composition.runtime_catalog import RUNTIME_CATALOG
from plugins.channels.contract import (
    CHANNEL_INPUT_V2 as CHANNEL_INPUT,
    CHANNELS,
    ChannelCapability,
    ChannelDefinition,
    InboundIdentity,
    RawInbound,
)
from plugins.ledger.contract import MESSAGE_CATALOG
from plugins.sources.contract import SOURCE_INTERRUPT_V2 as SOURCE_INTERRUPT

from .config import QQChannelConfig

if TYPE_CHECKING:
    from .channel import QQChannelAdapter, build_qq_channel

api_version = 3
name = "qq_channel"
version = "4.0.0"
desc = "QQ 官方机器人（开放平台 WebSocket / OpenAPI）收发渠道适配器"
author = "Akashic"
inject = (PLUGIN_CONFIG, RUNTIME_CATALOG, CREDENTIALS)
function_inject = (CHANNELS, CHANNEL_INPUT, CREDENTIALS, MESSAGE_CATALOG, SOURCE_INTERRUPT)
Config = QQChannelConfig


async def run(ctx: Context) -> None:
    """仅在配置启用时注册 QQ 官方机器人渠道。"""
    config = Config.model_validate(ctx.config)
    if not config.enabled:
        return
    from .channel import build_qq_channel

    async def interrupt(raw: RawInbound) -> bool:
        session_id = f"qq:{raw.message.chat_id}"
        reader = ctx.require(MESSAGE_CATALOG).reader(session_id)
        return await ctx.require(SOURCE_INTERRUPT)(reader, raw.message_id, raw.message.channel)

    capabilities = {
        ChannelCapability.INBOUND,
        ChannelCapability.OUTBOUND,
        ChannelCapability.CONTROL,
    }
    if config.enable_streaming and config.markdown_support:
        capabilities.add(ChannelCapability.TURN_STREAM)

    await ctx.require(CHANNELS).register(
        ctx,
        ChannelDefinition(
            name="qq",
            capabilities=frozenset(capabilities),
            factory=partial(build_qq_channel, create_client=partial(ctx.require(CREDENTIALS).create, ctx)),
            config=ctx.config,
            interrupt=interrupt,
            inbound_identity=InboundIdentity.PROVIDER_MESSAGE_ID,
        ),
    )


async def apply(ctx: Context) -> None:
    """设置入口常驻，业务依赖只影响功能分支。"""
    from .settings import mount

    function = await ctx.inject(function_inject, run, name="function")
    await mount(ctx, Config, function)


def __getattr__(attr: str) -> object:
    if attr in {"QQChannelAdapter", "build_qq_channel"}:
        from . import channel

        return getattr(channel, attr)
    raise AttributeError(attr)


__all__ = [
    "Config",
    "QQChannelAdapter",
    "api_version",
    "apply",
    "author",
    "build_qq_channel",
    "desc",
    "inject",
    "name",
    "version",
]

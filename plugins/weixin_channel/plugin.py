"""微信个人号（iLink ClawBot）Akashic v3 渠道插件入口。"""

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

from .config import WeixinChannelConfig

if TYPE_CHECKING:
    from .channel import WeixinChannelAdapter, build_weixin_channel

api_version = 3
name = "weixin_channel"
version = "1.0.0"
desc = "微信个人号（iLink ClawBot）收发渠道适配器"
author = "Akashic"
inject = (PLUGIN_CONFIG, RUNTIME_CATALOG, CREDENTIALS)
function_inject = (CHANNELS, CHANNEL_INPUT, CREDENTIALS, MESSAGE_CATALOG, SOURCE_INTERRUPT)
Config = WeixinChannelConfig


async def run(ctx: Context) -> None:
    """仅在配置启用时注册微信渠道，未启用时不占启动成本。"""
    config = Config.model_validate(ctx.config)
    if not config.enabled:
        return
    from .channel import build_weixin_channel

    async def interrupt(raw: RawInbound) -> bool:
        session_id = f"weixin:{raw.message.chat_id}"
        reader = ctx.require(MESSAGE_CATALOG).reader(session_id)
        return await ctx.require(SOURCE_INTERRUPT)(reader, raw.message_id, raw.message.channel)

    await ctx.require(CHANNELS).register(
        ctx,
        ChannelDefinition(
            name="weixin",
            capabilities=frozenset(
                {ChannelCapability.INBOUND, ChannelCapability.OUTBOUND, ChannelCapability.CONTROL}
            ),
            factory=partial(build_weixin_channel, create_client=partial(ctx.require(CREDENTIALS).create, ctx)),
            config=ctx.config,
            interrupt=interrupt,
            inbound_identity=InboundIdentity.PROVIDER_MESSAGE_ID,
        ),
    )


async def apply(ctx: Context) -> None:
    """设置与扫码入口常驻，业务依赖只影响功能分支。"""
    from .settings import mount

    function = await ctx.inject(function_inject, run, name="function")
    await mount(ctx, Config, function)


def __getattr__(attr: str) -> object:
    if attr in {"WeixinChannelAdapter", "build_weixin_channel"}:
        from . import channel

        return getattr(channel, attr)
    raise AttributeError(attr)


__all__ = [
    "Config",
    "WeixinChannelAdapter",
    "api_version",
    "apply",
    "author",
    "build_weixin_channel",
    "desc",
    "inject",
    "name",
    "version",
]

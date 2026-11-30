"""固定凭据的微信（iLink）出站推送插件；不创建长轮询收件实例。"""

from __future__ import annotations

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from agent.plugin_composition import CREDENTIALS, Context, CredentialRef
from agent.plugin_composition.plugin_config import PLUGIN_CONFIG
from agent.plugin_composition.runtime_catalog import RUNTIME_CATALOG
from plugins.delivery.contract import DELIVERY_SENDERS
from plugins.ledger.contract import ARTIFACT_READ, MESSAGE_CATALOG
from .config import (
    DEFAULT_BASE_URL,
    DEFAULT_CDN_BASE_URL,
    validate_http_base_url,
)

api_version = 3
name = "weixin_sender"
version = "1.0.0"
desc = "用固定凭据向微信个人号（iLink）发送正文和附件"
author = "Akashic"
inject = (PLUGIN_CONFIG, RUNTIME_CATALOG, CREDENTIALS)
function_inject = (DELIVERY_SENDERS, CREDENTIALS, MESSAGE_CATALOG, ARTIFACT_READ)


class Config(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    enabled: bool | None = False
    token: CredentialRef | None = None
    channel: str = Field(default="weixin", pattern=r"^[a-z][a-z0-9_-]{0,63}$")
    base_url: str = DEFAULT_BASE_URL
    cdn_base_url: str = DEFAULT_CDN_BASE_URL
    timeout_seconds: float = Field(default=30.0, gt=0, allow_inf_nan=False)

    @model_validator(mode="after")
    def check(self) -> Self:
        validate_http_base_url(self.base_url, "base_url")
        validate_http_base_url(self.cdn_base_url, "cdn_base_url")
        if self.enabled and self.token is None:
            raise ValueError("启用微信发送需要 iLink Token")
        return self


async def run(ctx: Context) -> None:
    config = Config.model_validate(ctx.config)
    if not config.enabled:
        return
    token_ref = config.token
    assert token_ref is not None

    import aiohttp
    from .client import ILinkConfig

    from .sender import WeixinSender

    # 与 weixin_channel 共享同目录下的 context_tokens.json（同机部署时自动复用最近入站上下文）
    channel_token_store = ctx.data_root.parent / "weixin_channel-release" / "context_tokens.json"

    @asynccontextmanager
    async def open_sender() -> AsyncGenerator[WeixinSender]:
        async with ctx.require(CREDENTIALS).open(ctx, {"token": token_ref}) as credentials:
            ilink_cfg = ILinkConfig(
                token=credentials.credential(token_ref),
                base_url=config.base_url.rstrip("/"),
                cdn_base_url=config.cdn_base_url.rstrip("/"),
            )
            async with aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=config.timeout_seconds),
                trust_env=True,
            ) as client:
                yield WeixinSender(
                    client,
                    ilink_cfg,
                    ctx.require(MESSAGE_CATALOG),
                    ctx.require(ARTIFACT_READ),
                    context_token_store=channel_token_store,
                )

    _ = await ctx.require(DELIVERY_SENDERS).register(
        ctx,
        name=config.channel,
        idempotent=False,
        open=open_sender,
    )


async def apply(ctx: Context) -> None:
    """设置入口常驻，业务依赖只影响功能分支。"""
    from .settings import mount

    function = await ctx.inject(function_inject, run, name="function")
    await mount(ctx, Config, function)

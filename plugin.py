"""固定凭据的 QQ 官方机器人出站推送插件；不创建 WebSocket 收件实例。"""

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
from .config import DEFAULT_API_BASE, DEFAULT_TOKEN_URL, validate_http_url

api_version = 3
name = "qq_sender"
version = "2.0.0"
desc = "用 QQ 官方机器人凭据发送正文和附件"
author = "Akashic"
inject = (PLUGIN_CONFIG, RUNTIME_CATALOG, CREDENTIALS)
function_inject = (DELIVERY_SENDERS, CREDENTIALS, MESSAGE_CATALOG, ARTIFACT_READ)


class Config(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    enabled: bool | None = False
    app_id: str = ""
    client_secret: CredentialRef | None = None
    channel: str = Field(default="qq", pattern=r"^[a-z][a-z0-9_-]{0,63}$")
    api_base: str = DEFAULT_API_BASE
    token_url: str = DEFAULT_TOKEN_URL
    markdown_support: bool = False
    timeout_seconds: float = Field(default=30.0, gt=0, allow_inf_nan=False)

    @model_validator(mode="after")
    def check(self) -> Self:
        validate_http_url(self.api_base, "api_base")
        validate_http_url(self.token_url, "token_url")
        if self.enabled:
            if not self.app_id.strip():
                raise ValueError("启用 QQ 发送需要 App ID")
            if self.client_secret is None:
                raise ValueError("启用 QQ 发送需要 Client Secret")
        return self


async def run(ctx: Context) -> None:
    config = Config.model_validate(ctx.config)
    if not config.enabled:
        return
    secret_ref = config.client_secret
    assert secret_ref is not None

    import aiohttp
    from .client import QQBotClient

    from .sender import QQSender

    @asynccontextmanager
    async def open_sender() -> AsyncGenerator[QQSender]:
        async with ctx.require(CREDENTIALS).open(ctx, {"client_secret": secret_ref}) as credentials:
            async with aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=config.timeout_seconds),
                trust_env=True,
            ) as http:
                client = QQBotClient(
                    http,
                    app_id=config.app_id,
                    client_secret=credentials.credential(secret_ref),
                    api_base=config.api_base,
                    token_url=config.token_url,
                )
                yield QQSender(
                    client,
                    markdown_support=config.markdown_support,
                    catalog=ctx.require(MESSAGE_CATALOG),
                    artifacts=ctx.require(ARTIFACT_READ),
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

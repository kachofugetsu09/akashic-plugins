"""qq_sender 的设置、在线鉴权探测与引导登记。"""

from __future__ import annotations

from contextlib import AsyncExitStack
from typing import Any, cast

import aiohttp
from pydantic import BaseModel

from agent.plugin_composition import CREDENTIALS, Context, CredentialRef, ServiceKey
from agent.plugin_composition.config_input import save_credential
from agent.plugin_composition.context import FiberHandle
from agent.plugin_composition.plugin_config import PLUGIN_CONFIG
from agent.plugin_composition.runtime_catalog import RUNTIME_CATALOG
from plugins.delivery.contract import DELIVERY_SENDERS
from plugins.onboarding.contract import ONBOARDING, Step
from .client import QQAPIStatusError, QQBotClient
from .config import DEFAULT_API_BASE, DEFAULT_TOKEN_URL
from plugins.ui.contract import UI, Configuration

SETTINGS = ServiceKey[Configuration]("qq_sender.settings.v1")
FIELDS = ("channel", "app_id", "api_base", "token_url", "markdown_support", "timeout_seconds")
SETTINGS_SLOT_DIGEST = {
    "shell.settings-plugins.v1": "1823b19c778297893495ca9193d688e24c99d079effbaf5ecf0d1148ae0a1aa2",
}


class Settings:
    def __init__(self, ctx: Context, model: type[BaseModel], function: FiberHandle) -> None:
        self.ctx = ctx
        self.model = model
        self.function = function

    def choice(self) -> dict[str, object]:
        return {"enabled": self.ctx.config.get("enabled", False)}

    async def read(self) -> dict[str, object]:
        async with self.ctx.runtime_scope():
            config = self.model.model_validate(self.ctx.config)
            values = config.model_dump()
            graph = self.ctx.require(RUNTIME_CATALOG)(self.ctx)
            own = next(
                item
                for item in cast(list[dict[str, Any]], graph["plugins"])
                if item["id"] == self.ctx.runtime.plugin_id
            )
            fiber = next(
                item
                for item in own["composition"]["fibers"]
                if item["fiber_id"] == self.function.fiber_id
            )
            missing = fiber["missing_services"]
            enabled = values["enabled"]
            return {
                **self.ctx.require(PLUGIN_CONFIG).read(self.ctx),
                "enabled": enabled,
                "ready": enabled is True and self.function.state.value == "active",
                "can_enable": not missing,
                "blocked": bool(missing),
                "reason": "缺少前置能力：" + "、".join(missing) if missing else (fiber["error"] or ""),
                "values": {key: values[key] for key in FIELDS},
                "has_token": bool(values.get("client_secret")),
            }

    async def save(
        self,
        request_id: str,
        expected_input: str,
        values: dict[str, object],
    ) -> dict[str, object]:
        async with self.ctx.runtime_scope():
            if set(values) - {*FIELDS, "enabled", "client_secret"}:
                raise ValueError("配置包含不支持的字段")
            if type(values.get("enabled")) is not bool:
                raise ValueError("请选择开启或关闭")
            if values["enabled"]:
                current = await self.read()
                if not current["can_enable"]:
                    raise ValueError(str(current["reason"]))
            config = dict(self.ctx.config)
            secret = values.get("client_secret")
            if secret is not None and not isinstance(secret, str):
                raise ValueError("client_secret 必须是字符串")
            config.update({key: value for key, value in values.items() if key != "client_secret"})
            self.model.model_validate({**config, "enabled": False})

            if values["enabled"]:
                app_id = str(config.get("app_id", "") or "").strip()
                if not app_id:
                    raise ValueError("请填写 QQ 机器人 App ID")
                async with AsyncExitStack() as stack:
                    probe_secret = secret.strip() if isinstance(secret, str) else ""
                    if not probe_secret and config.get("client_secret") is not None:
                        ref = cast(CredentialRef, config["client_secret"])
                        creds = await stack.enter_async_context(
                            self.ctx.require(CREDENTIALS).open(self.ctx, {"client_secret": ref})
                        )
                        probe_secret = creds.credential(ref).strip()
                    if not probe_secret:
                        raise ValueError("请填写 QQ 机器人 Client Secret")
                    try:
                        async with aiohttp.ClientSession(
                            timeout=aiohttp.ClientTimeout(total=10.0),
                            trust_env=True,
                        ) as http:
                            client = QQBotClient(
                                http,
                                app_id=app_id,
                                client_secret=probe_secret,
                                api_base=str(config.get("api_base", DEFAULT_API_BASE) or DEFAULT_API_BASE),
                                token_url=str(config.get("token_url", DEFAULT_TOKEN_URL) or DEFAULT_TOKEN_URL),
                            )
                            await client.access_token()
                    except QQAPIStatusError as error:
                        raise ValueError(f"QQ 开放平台鉴权失败（HTTP {error.status_code}），请检查 App ID / Client Secret") from None
                    except (aiohttp.ClientError, TimeoutError, RuntimeError, ValueError) as error:
                        raise ValueError(f"QQ 开放平台连接验证失败：{error}") from None

            if secret and secret.strip():
                config["client_secret"] = save_credential(self.ctx.data_root, secret.strip())
            checked = self.model.model_validate(config).model_dump(exclude={"client_secret"})
            if "client_secret" in config:
                checked["client_secret"] = config["client_secret"]
            return await self.ctx.require(PLUGIN_CONFIG).apply(
                self.ctx,
                request_id=request_id,
                expected_input=expected_input,
                config=checked,
            )

    def receipt(self, request_id: str) -> dict[str, object]:
        return self.ctx.entrypoint(lambda: self.ctx.require(PLUGIN_CONFIG).receipt(self.ctx, request_id))()


async def mount(ctx: Context, model: type[BaseModel], function: FiberHandle) -> None:
    settings = Settings(ctx, model, function)
    await ctx.provide(SETTINGS, settings)

    async def contribute(child: Context) -> None:
        await child.require(ONBOARDING).register(
            child,
            Step("configure", "QQ 机器人发送", "channels", "qq_sender-settings", settings.read, (function.fiber_id,)),
        )

    async def ui(child: Context) -> None:
        await child.require(UI).register(
            child,
            web="web_module.js",
            configuration_key=SETTINGS,
            requires=("shell.settings-plugins.v1",),
            contract_digests=SETTINGS_SLOT_DIGEST,
        )

    async def candidate(child: Context) -> None:
        await child.require(DELIVERY_SENDERS).candidate(
            child,
            name=str(ctx.config.get("channel", "qq")),
            title="QQ 机器人发送",
            route="qq_sender-settings",
            status=settings.choice,
        )

    await ctx.inject((ONBOARDING,), contribute, name="onboarding")
    await ctx.inject((UI, SETTINGS), ui, name="settings-ui")
    await ctx.inject((DELIVERY_SENDERS,), candidate, name="sender-candidate")

"""weixin_sender 的设置、校验与引导登记。"""

from __future__ import annotations

from typing import Any, cast

from pydantic import BaseModel

from agent.plugin_composition import Context, ServiceKey
from agent.plugin_composition.config_input import save_credential
from agent.plugin_composition.context import FiberHandle
from agent.plugin_composition.plugin_config import PLUGIN_CONFIG
from agent.plugin_composition.runtime_catalog import RUNTIME_CATALOG
from plugins.delivery.contract import DELIVERY_SENDERS
from plugins.onboarding.contract import ONBOARDING, Step
from plugins.ui.contract import UI, Configuration

SETTINGS = ServiceKey[Configuration]("weixin_sender.settings.v1")
FIELDS = ("channel", "base_url", "cdn_base_url", "timeout_seconds")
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
                "has_token": bool(values.get("token")),
            }

    async def save(
        self,
        request_id: str,
        expected_input: str,
        values: dict[str, object],
    ) -> dict[str, object]:
        async with self.ctx.runtime_scope():
            if set(values) - {*FIELDS, "enabled", "token"}:
                raise ValueError("配置包含不支持的字段")
            if type(values.get("enabled")) is not bool:
                raise ValueError("请选择开启或关闭")
            if values["enabled"]:
                current = await self.read()
                if not current["can_enable"]:
                    raise ValueError(str(current["reason"]))
            config = dict(self.ctx.config)
            token = values.get("token")
            if token is not None and not isinstance(token, str):
                raise ValueError("token 必须是字符串")
            config.update({key: value for key, value in values.items() if key != "token"})
            self.model.model_validate({**config, "enabled": False})
            if values["enabled"] and not (token and token.strip()) and config.get("token") is None:
                raise ValueError("请填写微信 iLink Token")
            if token and token.strip():
                config["token"] = save_credential(self.ctx.data_root, token.strip())
            checked = self.model.model_validate(config).model_dump(exclude={"token"})
            if "token" in config:
                checked["token"] = config["token"]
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
            Step("configure", "微信发送", "channels", "weixin_sender-settings", settings.read, (function.fiber_id,)),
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
            name=str(ctx.config.get("channel", "weixin")),
            title="微信发送",
            route="weixin_sender-settings",
            status=settings.choice,
        )

    await ctx.inject((ONBOARDING,), contribute, name="onboarding")
    await ctx.inject((UI, SETTINGS), ui, name="settings-ui")
    await ctx.inject((DELIVERY_SENDERS,), candidate, name="sender-candidate")

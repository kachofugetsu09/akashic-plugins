"""weixin_channel 的设置、扫码登录服务与引导步骤。"""

from __future__ import annotations

from contextlib import AsyncExitStack
import logging
from typing import Any, cast
import uuid

import aiohttp
from pydantic import BaseModel

from agent.plugin_composition import CREDENTIALS, Context, CredentialRef, ServiceKey
from agent.plugin_composition.config_input import save_credential
from agent.plugin_composition.context import FiberHandle
from agent.plugin_composition.plugin_config import PLUGIN_CONFIG
from agent.plugin_composition.runtime_catalog import RUNTIME_CATALOG
from plugins.onboarding.contract import ONBOARDING, Step
from plugins.ui.contract import UI, Configuration

from .client import ILinkClient, is_ilink_host, is_localhost_url
from .config import DEFAULT_BASE_URL, validate_http_base_url
from .qr_svg import render_qr_svg_data_url

logger = logging.getLogger(__name__)

SETTINGS = ServiceKey[Configuration]("weixin_channel.settings.v1")
QR_LOGIN = ServiceKey["WeixinQrLogin"]("weixin_channel.qr_login.v1")
FIELDS = ("base_url", "cdn_base_url", "poll_timeout_seconds", "enable_typing", "allow_from")
SETTINGS_SLOT_DIGEST = {
    "shell.settings-plugins.v1": "1823b19c778297893495ca9193d688e24c99d079effbaf5ecf0d1148ae0a1aa2",
}


def _qr_status_message(status: str) -> str:
    messages = {
        "wait": "请打开手机微信扫描上方二维码…",
        "scanned": "已扫码，请在手机微信上点击确认登录",
        "need_verify_code": "请在下方输入手机微信上显示的验证码后继续",
        "verify_code_blocked": "验证码校验未通过，请重新获取二维码",
        "already_bound": "该微信机器人已绑定当前实例，已自动启用",
        "confirmed": "微信扫码绑定成功，已保存凭据并自动启用",
        "expired": "二维码已过期，请点击重新获取",
    }
    return messages.get(status, f"当前状态：{status}")


class Settings:
    """微信渠道配置表单后端。"""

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
        """校验后保留未编辑字段，关闭不会清除已保存凭据。"""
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
            if values["enabled"]:
                if not (token and token.strip()) and config.get("token") is None:
                    raise ValueError("请先通过微信扫码绑定，或手动填写 iLink Token")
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


class WeixinQrLogin:
    """微信 iLink 扫码登录服务（1:1 对齐 Memoh qr_handler.go）。"""

    def __init__(self, ctx: Context, settings: Settings) -> None:
        self.ctx = ctx
        self.settings = settings

    async def _local_tokens(self) -> list[str]:
        token_ref = self.ctx.config.get("token")
        if not isinstance(token_ref, CredentialRef):
            return []
        try:
            async with AsyncExitStack() as stack:
                creds = await stack.enter_async_context(
                    self.ctx.require(CREDENTIALS).open(self.ctx, {"token": token_ref})
                )
                tok = creds.credential(token_ref).strip()
                return [tok] if tok else []
        except BaseException:
            return []

    def _effective_base_url(self, override: str = "") -> str:
        raw = override.strip() or str(self.ctx.config.get("base_url", DEFAULT_BASE_URL) or DEFAULT_BASE_URL)
        return validate_http_base_url(raw, "base_url")

    async def start(self, *, base_url: str = "") -> dict[str, object]:
        async with self.ctx.runtime_scope():
            api_base = self._effective_base_url(base_url)
            local_tokens = await self._local_tokens()
            async with aiohttp.ClientSession(trust_env=True) as session:
                client = ILinkClient(session)
                qr = await client.fetch_qr_code(api_base, local_tokens)
            qr_code = str(qr.get("qrcode", "") or "").strip()
            qr_url = str(qr.get("qrcode_img_content", "") or "").strip()
            qr_content = qr_url or qr_code
            if not qr_content:
                raise ValueError("微信 iLink 未返回有效二维码内容")
            svg_data_url = render_qr_svg_data_url(qr_content)
            return {
                "qr_code": qr_code,
                "qr_code_url": qr_url,
                "qr_svg_data_url": svg_data_url,
                "message": "请打开手机微信扫描二维码",
            }

    async def poll(
        self,
        *,
        qr_code: str,
        poll_host: str = "",
        verify_code: str = "",
        base_url: str = "",
    ) -> dict[str, object]:
        async with self.ctx.runtime_scope():
            cleaned_qr = qr_code.strip()
            if not cleaned_qr:
                raise ValueError("qr_code 不能为空")
            configured_base = self._effective_base_url(base_url)
            allow_local = is_localhost_url(configured_base)
            cleaned_host = poll_host.strip()
            api_base = configured_base
            if cleaned_host:
                if not is_ilink_host(cleaned_host, allow_localhost=allow_local):
                    raise ValueError(f"拒绝不受信任的重定向域名: {cleaned_host}")
                scheme = "http" if allow_local and cleaned_host.split(":", 1)[0] in {"localhost", "127.0.0.1"} else "https"
                api_base = f"{scheme}://{cleaned_host}"

            async with aiohttp.ClientSession(trust_env=True) as session:
                client = ILinkClient(session)
                raw = await client.poll_qr_status(api_base, cleaned_qr, verify_code.strip())

            status = str(raw.get("status", "wait") or "wait").strip()
            next_host = cleaned_host
            saved = False

            if status == "scaned_but_redirect":
                status = "scanned"
                redirect_host = str(raw.get("redirect_host", "") or "").strip()
                if is_ilink_host(redirect_host, allow_localhost=allow_local):
                    next_host = redirect_host
                else:
                    logger.warning("微信扫码忽略不受信任的 redirect_host: %s", redirect_host)
            elif status == "need_verifycode":
                status = "need_verify_code"
            elif status == "binded_redirect":
                status = "already_bound"
                await self._ensure_enabled()
                saved = True
            elif status == "confirmed":
                bot_token = str(raw.get("bot_token", "") or "").strip()
                returned_base = str(raw.get("baseurl", "") or "").strip()
                if bot_token:
                    await self._save_confirmed(bot_token, returned_base or configured_base)
                    saved = True

            return {
                "status": status,
                "message": _qr_status_message(status),
                "poll_host": next_host,
                "saved": saved,
            }

    async def _save_confirmed(self, bot_token: str, base_url: str) -> None:
        current = await self.settings.read()
        expected_input = str(current.get("input_ref", ""))
        await self.settings.save(
            request_id=f"weixin-qr-{uuid.uuid4().hex}",
            expected_input=expected_input,
            values={
                "enabled": True,
                "token": bot_token,
                "base_url": validate_http_base_url(base_url, "base_url"),
            },
        )

    async def _ensure_enabled(self) -> None:
        current = await self.settings.read()
        if current.get("enabled") is True:
            return
        if not current.get("has_token"):
            return
        expected_input = str(current.get("input_ref", ""))
        await self.settings.save(
            request_id=f"weixin-qr-rebind-{uuid.uuid4().hex}",
            expected_input=expected_input,
            values={"enabled": True},
        )


async def mount(ctx: Context, model: type[BaseModel], function: FiberHandle) -> None:
    from . import dashboard

    settings = Settings(ctx, model, function)
    qr_login = WeixinQrLogin(ctx, settings)
    await ctx.provide(SETTINGS, settings)
    await ctx.provide(QR_LOGIN, qr_login)

    async def contribute(child: Context) -> None:
        await child.require(ONBOARDING).register(
            child,
            Step("configure", "微信接入", "channels", "weixin_channel-settings", settings.read, (function.fiber_id,)),
        )

    async def ui(child: Context) -> None:
        await child.require(UI).register(
            child,
            web="web_module.js",
            dashboard=lambda: dashboard,
            configuration_key=SETTINGS,
            requires=("shell.settings-plugins.v1",),
            contract_digests=SETTINGS_SLOT_DIGEST,
        )

    await ctx.inject((ONBOARDING,), contribute, name="onboarding")
    await ctx.inject((UI, SETTINGS, QR_LOGIN), ui, name="settings-ui")

"""weixin_channel 的设置、服务端托管扫码会话与引导步骤。"""

from __future__ import annotations

from contextlib import AsyncExitStack
from dataclasses import dataclass
import logging
import secrets
import time
from typing import Any, cast

import aiohttp
from pydantic import BaseModel

from agent.plugin_composition import CREDENTIALS, Context, CredentialRef, ServiceKey
from agent.plugin_composition.config_input import save_credential
from agent.plugin_composition.context import FiberHandle
from agent.plugin_composition.plugin_config import PLUGIN_CONFIG
from agent.plugin_composition.runtime_catalog import RUNTIME_CATALOG
from plugins.onboarding.contract import ONBOARDING, Step
from plugins.ui.contract import UI, Configuration

from .client import ILinkClient, is_ilink_host, is_localhost_url, is_trusted_ilink_base_url
from .config import DEFAULT_BASE_URL, validate_http_base_url
from .qr_svg import render_qr_svg_data_url

logger = logging.getLogger(__name__)

SETTINGS = ServiceKey[Configuration]("weixin_channel.settings.v1")
QR_LOGIN = ServiceKey["WeixinQrLogin"]("weixin_channel.qr_login.v1")
FIELDS = ("base_url", "cdn_base_url", "poll_timeout_seconds", "enable_typing", "allow_from")
SETTINGS_SLOT_DIGEST = {
    "shell.settings-plugins.v1": "1823b19c778297893495ca9193d688e24c99d079effbaf5ecf0d1148ae0a1aa2",
}
_QR_SESSION_TTL_S = 600.0
_MAX_QR_SESSIONS = 32


def _qr_status_message(status: str) -> str:
    messages = {
        "wait": "请打开手机微信扫描上方二维码…",
        "scanned": "已扫码，请在手机微信上点击确认登录",
        "need_verify_code": "请在下方输入手机微信上显示的验证码后继续",
        "verify_code_blocked": "验证码校验未通过，请重新获取二维码",
        "already_bound": "该微信机器人已绑定当前实例，正在确认生效状态…",
        "confirmed": "已确认扫码，正在保存凭据并应用配置…",
        "expired": "二维码已过期，请点击重新获取",
        "error": "扫码登录未能完成，请重试",
    }
    return messages.get(status, f"当前状态：{status}")


@dataclass
class _QrSession:
    session_id: str
    qr_code: str
    api_base: str
    allow_local: bool
    request_id: str
    created_at: float
    poll_host: str = ""
    finished: bool = False
    final_response: dict[str, object] | None = None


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
    """服务端托管状态的微信 iLink 扫码登录服务。

    不接受浏览器传入的 base_url / poll_host / qr_code，始终从已提交的插件配置读取上游地址，
    防止把本地凭据泄露到不受信任目标；同一扫码会话使用稳定 request_id 保证幂等提交。
    """

    def __init__(self, ctx: Context, settings: Settings) -> None:
        self.ctx = ctx
        self.settings = settings
        self._sessions: dict[str, _QrSession] = {}

    def _gc_sessions(self) -> None:
        now = time.monotonic()
        expired = [sid for sid, sess in self._sessions.items() if now - sess.created_at > _QR_SESSION_TTL_S]
        for sid in expired:
            self._sessions.pop(sid, None)
        if len(self._sessions) > _MAX_QR_SESSIONS:
            oldest = sorted(self._sessions.items(), key=lambda item: item[1].created_at)
            for sid, _ in oldest[: len(self._sessions) - _MAX_QR_SESSIONS]:
                self._sessions.pop(sid, None)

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

    def _configured_base_url(self) -> tuple[str, bool]:
        raw = str(self.ctx.config.get("base_url", DEFAULT_BASE_URL) or DEFAULT_BASE_URL)
        cleaned = validate_http_base_url(raw, "base_url")
        allow_local = is_localhost_url(cleaned)
        if not is_trusted_ilink_base_url(cleaned, allow_localhost=allow_local):
            raise ValueError("已配置的 iLink API 地址不是受信任的微信域名，已拒绝发起扫码")
        return cleaned, allow_local

    async def start(self) -> dict[str, object]:
        async with self.ctx.runtime_scope():
            self._gc_sessions()
            api_base, allow_local = self._configured_base_url()
            local_tokens = await self._local_tokens()
            async with aiohttp.ClientSession(trust_env=True) as session:
                client = ILinkClient(session)
                qr = await client.fetch_qr_code(api_base, local_tokens)
            qr_code = str(qr.get("qrcode", "") or "").strip()
            qr_url = str(qr.get("qrcode_img_content", "") or "").strip()
            qr_content = qr_url or qr_code
            if not qr_code or not qr_content:
                raise ValueError("微信 iLink 未返回有效二维码内容")
            svg_data_url = render_qr_svg_data_url(qr_content)
            session_id = secrets.token_urlsafe(16)
            self._sessions[session_id] = _QrSession(
                session_id=session_id,
                qr_code=qr_code,
                api_base=api_base,
                allow_local=allow_local,
                request_id=f"weixin-qr-{session_id}",
                created_at=time.monotonic(),
            )
            return {
                "session_id": session_id,
                "qr_svg_data_url": svg_data_url,
                "message": "请打开手机微信扫描二维码",
            }

    async def poll(self, *, session_id: str, verify_code: str = "") -> dict[str, object]:
        async with self.ctx.runtime_scope():
            self._gc_sessions()
            sess = self._sessions.get(session_id.strip())
            if sess is None:
                raise ValueError("扫码会话不存在或已过期，请重新生成二维码")
            if sess.finished and sess.final_response is not None:
                return dict(sess.final_response)

            poll_base = sess.api_base
            if sess.poll_host:
                scheme = (
                    "http"
                    if sess.allow_local and sess.poll_host.split(":", 1)[0] in {"localhost", "127.0.0.1"}
                    else "https"
                )
                poll_base = f"{scheme}://{sess.poll_host}"

            async with aiohttp.ClientSession(trust_env=True) as http:
                client = ILinkClient(http)
                raw = await client.poll_qr_status(poll_base, sess.qr_code, verify_code.strip())

            status = str(raw.get("status", "wait") or "wait").strip()
            request_id = ""
            saved = False
            custom_message = ""

            if status == "scaned_but_redirect":
                status = "scanned"
                redirect_host = str(raw.get("redirect_host", "") or "").strip()
                if is_ilink_host(redirect_host, allow_localhost=sess.allow_local):
                    sess.poll_host = redirect_host
                else:
                    logger.warning("微信扫码忽略不受信任的 redirect_host")
            elif status == "need_verifycode":
                status = "need_verify_code"
            elif status == "binded_redirect":
                current = await self.settings.read()
                if not current.get("has_token"):
                    status = "error"
                    custom_message = "当前实例未找到已保存的微信凭据，请重新扫码绑定"
                    sess.finished = True
                else:
                    status = "already_bound"
                    if current.get("enabled") is not True:
                        await self.settings.save(
                            request_id=sess.request_id,
                            expected_input=str(current.get("input_ref", "")),
                            values={"enabled": True},
                        )
                        request_id = sess.request_id
                    saved = True
                    sess.finished = True
            elif status == "confirmed":
                bot_token = str(raw.get("bot_token", "") or "").strip()
                if not bot_token:
                    status = "error"
                    custom_message = "微信确认登录但未返回有效 Token，请重新生成二维码再试"
                    sess.finished = True
                else:
                    returned_base = str(raw.get("baseurl", "") or "").strip()
                    target_base = sess.api_base
                    if returned_base:
                        if is_trusted_ilink_base_url(returned_base, allow_localhost=sess.allow_local):
                            target_base = validate_http_base_url(returned_base, "base_url")
                        else:
                            logger.warning("微信扫码忽略不受信任的上游 baseurl，保持原配置地址")
                    current = await self.settings.read()
                    await self.settings.save(
                        request_id=sess.request_id,
                        expected_input=str(current.get("input_ref", "")),
                        values={
                            "enabled": True,
                            "token": bot_token,
                            "base_url": target_base,
                        },
                    )
                    request_id = sess.request_id
                    saved = True
                    sess.finished = True
            elif status in {"expired", "verify_code_blocked"}:
                sess.finished = True

            response: dict[str, object] = {
                "status": status,
                "message": custom_message or _qr_status_message(status),
                "request_id": request_id,
                "saved": saved,
            }
            if sess.finished:
                sess.final_response = dict(response)
            return response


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

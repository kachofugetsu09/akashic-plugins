"""腾讯 iLink 个人微信 ClawBot HTTP 客户端。

1:1 转译自 Memoh weixin/client.go + weixin/outbound.go + weixin/types.go
（源自 @tencent-weixin/openclaw-weixin 2.4.9，MIT）。
"""

from __future__ import annotations

import base64
from dataclasses import dataclass
import hashlib
import json
import logging
import os
import secrets
import struct
from typing import Any
from urllib.parse import quote, urlsplit

import aiohttp

from .config import DEFAULT_BOT_TYPE
from .crypto import (
    aes_ecb_padded_size,
    encode_aes_key_for_send,
    upload_cdn_bytes,
)

logger = logging.getLogger(__name__)

CHANNEL_VERSION = "2.4.9"
ILINK_CLIENT_VERSION = "132105"  # 0x00020409
ILINK_APP_ID = "bot"
BOT_AGENT = "Akashic/1.0.0"

ITEM_TYPE_NONE = 0
ITEM_TYPE_TEXT = 1
ITEM_TYPE_IMAGE = 2
ITEM_TYPE_VOICE = 3
ITEM_TYPE_FILE = 4
ITEM_TYPE_VIDEO = 5

MESSAGE_TYPE_USER = 1
MESSAGE_TYPE_BOT = 2

MESSAGE_STATE_FINISH = 2

UPLOAD_MEDIA_IMAGE = 1
UPLOAD_MEDIA_VIDEO = 2
UPLOAD_MEDIA_FILE = 3
UPLOAD_MEDIA_VOICE = 4

TYPING_STATUS_TYPING = 1
TYPING_STATUS_CANCEL = 2

SESSION_EXPIRED_ERRCODE = -14

DEFAULT_API_TIMEOUT_S = 15.0
DEFAULT_CONFIG_TIMEOUT_S = 10.0
NOTIFY_STOP_TIMEOUT_S = 3.0


def build_base_info() -> dict[str, str]:
    return {"channel_version": CHANNEL_VERSION, "bot_agent": BOT_AGENT}


def random_wechat_uin() -> str:
    num = struct.unpack(">I", os.urandom(4))[0]
    return base64.b64encode(str(num).encode("ascii")).decode("ascii")


def generate_client_id() -> str:
    return "akashic-weixin-" + secrets.token_hex(8)


def is_ilink_host(host: str, *, allow_localhost: bool = False) -> bool:
    """校验 iLink 重定向域名：默认仅放行 *.qq.com；本地模拟测试时允许 localhost[:port]。"""
    cleaned = host.strip().lower()
    if not cleaned or any(ch in cleaned for ch in "/@?#[] "):
        return False
    if allow_localhost:
        parsed = urlsplit(f"http://{cleaned}")
        if parsed.hostname in {"localhost", "127.0.0.1"} and not parsed.path and not parsed.username:
            return True
    if ":" in cleaned:
        return False
    return cleaned.endswith(".qq.com")


def is_trusted_ilink_base_url(url: str, *, allow_localhost: bool = False) -> bool:
    """校验服务端返回的 baseurl 是否属于受信任的 iLink 域名。"""
    parsed = urlsplit(url.strip())
    if not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
        return False
    host_lower = parsed.hostname.lower()
    if parsed.scheme == "https" and host_lower.endswith(".qq.com"):
        return True
    if allow_localhost and parsed.scheme in {"http", "https"} and host_lower in {"localhost", "127.0.0.1"}:
        return True
    return False


@dataclass(frozen=True, slots=True)
class ILinkConfig:
    token: str
    base_url: str
    cdn_base_url: str
    poll_timeout_seconds: int = 35
    enable_typing: bool = True


class ILinkClient:
    """封装 iLink getupdates / sendmessage / getuploadurl / getconfig / sendtyping / QR 接口。"""

    def __init__(self, session: aiohttp.ClientSession) -> None:
        self._session = session

    @staticmethod
    def _common_headers() -> dict[str, str]:
        return {
            "iLink-App-Id": ILINK_APP_ID,
            "iLink-App-ClientVersion": ILINK_CLIENT_VERSION,
        }

    def _post_headers(self, token: str) -> dict[str, str]:
        headers = self._common_headers()
        headers["Content-Type"] = "application/json"
        headers["AuthorizationType"] = "ilink_bot_token"
        headers["X-WECHAT-UIN"] = random_wechat_uin()
        if token.strip():
            headers["Authorization"] = f"Bearer {token.strip()}"
        return headers

    async def _api_post(
        self,
        base_url: str,
        endpoint: str,
        payload: dict[str, Any],
        *,
        token: str,
        timeout_s: float,
    ) -> dict[str, Any]:
        url = f"{base_url.rstrip('/')}/{endpoint.lstrip('/')}"
        raw_body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        timeout = aiohttp.ClientTimeout(total=timeout_s)
        async with self._session.post(
            url,
            data=raw_body,
            headers=self._post_headers(token),
            timeout=timeout,
        ) as resp:
            raw = await resp.read()
            if not 200 <= resp.status < 300:
                raise RuntimeError(f"iLink API {endpoint} 失败: HTTP {resp.status}")
        if not raw.strip():
            return {}
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise RuntimeError(f"iLink API {endpoint} 响应不是 JSON 对象")
        return data

    async def get_updates(
        self,
        cfg: ILinkConfig,
        get_updates_buf: str,
    ) -> dict[str, Any]:
        payload = {
            "get_updates_buf": get_updates_buf,
            "base_info": build_base_info(),
        }
        return await self._api_post(
            cfg.base_url,
            "ilink/bot/getupdates",
            payload,
            token=cfg.token,
            timeout_s=float(cfg.poll_timeout_seconds) + 5.0,
        )

    async def send_message(self, cfg: ILinkConfig, msg: dict[str, Any]) -> str:
        payload = {"msg": msg, "base_info": build_base_info()}
        data = await self._api_post(
            cfg.base_url,
            "ilink/bot/sendmessage",
            payload,
            token=cfg.token,
            timeout_s=DEFAULT_API_TIMEOUT_S,
        )
        ret = data.get("ret", 0)
        if ret not in (0, None):
            raise RuntimeError(f"微信 sendmessage 失败: ret={ret}")
        msg_id = data.get("message_id")
        return str(msg_id) if msg_id is not None else str(msg.get("client_id", ""))

    async def get_config(
        self,
        cfg: ILinkConfig,
        user_id: str,
        context_token: str,
    ) -> dict[str, Any]:
        payload = {
            "ilink_user_id": user_id,
            "context_token": context_token,
            "base_info": build_base_info(),
        }
        return await self._api_post(
            cfg.base_url,
            "ilink/bot/getconfig",
            payload,
            token=cfg.token,
            timeout_s=DEFAULT_CONFIG_TIMEOUT_S,
        )

    async def send_typing(
        self,
        cfg: ILinkConfig,
        user_id: str,
        typing_ticket: str,
        status: int,
    ) -> None:
        payload = {
            "ilink_user_id": user_id,
            "typing_ticket": typing_ticket,
            "status": status,
            "base_info": build_base_info(),
        }
        await self._api_post(
            cfg.base_url,
            "ilink/bot/sendtyping",
            payload,
            token=cfg.token,
            timeout_s=DEFAULT_CONFIG_TIMEOUT_S,
        )

    async def get_upload_url(self, cfg: ILinkConfig, req: dict[str, Any]) -> dict[str, Any]:
        payload = {**req, "base_info": build_base_info()}
        return await self._api_post(
            cfg.base_url,
            "ilink/bot/getuploadurl",
            payload,
            token=cfg.token,
            timeout_s=DEFAULT_API_TIMEOUT_S,
        )

    async def notify_start(self, cfg: ILinkConfig) -> None:
        await self._notify_lifecycle(cfg, "ilink/bot/msg/notifystart", DEFAULT_CONFIG_TIMEOUT_S)

    async def notify_stop(self, cfg: ILinkConfig) -> None:
        await self._notify_lifecycle(cfg, "ilink/bot/msg/notifystop", NOTIFY_STOP_TIMEOUT_S)

    async def _notify_lifecycle(self, cfg: ILinkConfig, endpoint: str, timeout_s: float) -> None:
        data = await self._api_post(
            cfg.base_url,
            endpoint,
            {"base_info": build_base_info()},
            token=cfg.token,
            timeout_s=timeout_s,
        )
        ret = data.get("ret", 0)
        if ret not in (0, None):
            raise RuntimeError(f"微信生命周期通知 {endpoint} 失败: ret={ret}")

    async def fetch_qr_code(
        self,
        api_base_url: str,
        local_tokens: list[str] | None = None,
    ) -> dict[str, Any]:
        endpoint = f"ilink/bot/get_bot_qrcode?bot_type={quote(DEFAULT_BOT_TYPE, safe='')}"
        return await self._api_post(
            api_base_url,
            endpoint,
            {"local_token_list": local_tokens or []},
            token="",
            timeout_s=DEFAULT_API_TIMEOUT_S,
        )

    async def poll_qr_status(
        self,
        api_base_url: str,
        qrcode: str,
        verify_code: str = "",
        *,
        timeout_s: float = 35.0,
    ) -> dict[str, Any]:
        url = f"{api_base_url.rstrip('/')}/ilink/bot/get_qrcode_status?qrcode={quote(qrcode, safe='')}"
        if verify_code.strip():
            url += f"&verify_code={quote(verify_code.strip(), safe='')}"
        try:
            async with self._session.get(
                url,
                headers=self._common_headers(),
                timeout=aiohttp.ClientTimeout(total=timeout_s),
            ) as resp:
                raw = await resp.read()
                if resp.status >= 500:
                    logger.warning("微信二维码轮询上游 5xx (%s)，按 wait 处理", resp.status)
                    return {"status": "wait"}
                if resp.status != 200:
                    raise RuntimeError(f"微信二维码状态轮询失败: HTTP {resp.status}")
        except (aiohttp.ClientError, TimeoutError):
            return {"status": "wait"}
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise RuntimeError("微信二维码轮询响应不是 JSON 对象")
        if data.get("status") == "scaned":
            data["status"] = "scanned"
        return data

    async def send_text(
        self,
        cfg: ILinkConfig,
        *,
        target: str,
        context_token: str,
        text: str,
    ) -> str:
        msg = {
            "to_user_id": target,
            "client_id": generate_client_id(),
            "message_type": MESSAGE_TYPE_BOT,
            "message_state": MESSAGE_STATE_FINISH,
            "item_list": [{"type": ITEM_TYPE_TEXT, "text_item": {"text": text}}],
            "context_token": context_token,
        }
        return await self.send_message(cfg, msg)

    async def send_media_bytes(
        self,
        cfg: ILinkConfig,
        *,
        target: str,
        context_token: str,
        data: bytes,
        upload_type: int,
        item_type: int,
        filename: str = "",
    ) -> str:
        if not context_token.strip():
            raise ValueError("发送微信媒体需要有效的 context_token")
        aes_key = os.urandom(16)
        filekey_hex = os.urandom(16).hex()
        raw_md5 = hashlib.md5(data, usedforsecurity=False).hexdigest()
        cipher_size = aes_ecb_padded_size(len(data))
        upload_resp = await self.get_upload_url(
            cfg,
            {
                "filekey": filekey_hex,
                "media_type": upload_type,
                "to_user_id": target,
                "rawsize": len(data),
                "rawfilemd5": raw_md5,
                "filesize": cipher_size,
                "no_need_thumb": True,
                "aeskey": aes_key.hex(),
            },
        )
        upload_param = str(upload_resp.get("upload_param", "") or "").strip()
        upload_full_url = str(upload_resp.get("upload_full_url", "") or "").strip()
        if not upload_param and not upload_full_url:
            raise RuntimeError("微信 getuploadurl 未返回 upload_param 或 upload_full_url")

        download_param = await upload_cdn_bytes(
            self._session,
            cdn_base_url=cfg.cdn_base_url,
            upload_param=upload_param,
            upload_full_url=upload_full_url,
            filekey=filekey_hex,
            plaintext=data,
            aes_key=aes_key,
        )
        cdn_media = {
            "encrypt_query_param": download_param,
            "aes_key": encode_aes_key_for_send(aes_key),
            "encrypt_type": 1,
        }
        if item_type == ITEM_TYPE_IMAGE:
            item: dict[str, Any] = {
                "type": ITEM_TYPE_IMAGE,
                "image_item": {"media": cdn_media, "mid_size": cipher_size},
            }
        elif item_type == ITEM_TYPE_VIDEO:
            item = {
                "type": ITEM_TYPE_VIDEO,
                "video_item": {"media": cdn_media, "video_size": cipher_size},
            }
        elif item_type == ITEM_TYPE_FILE:
            item = {
                "type": ITEM_TYPE_FILE,
                "file_item": {
                    "media": cdn_media,
                    "file_name": filename.strip() or "file",
                    "len": str(len(data)),
                },
            }
        else:
            raise ValueError(f"不支持的微信媒体类型: {item_type}")

        msg = {
            "to_user_id": target,
            "client_id": generate_client_id(),
            "message_type": MESSAGE_TYPE_BOT,
            "message_state": MESSAGE_STATE_FINISH,
            "item_list": [item],
            "context_token": context_token,
        }
        return await self.send_message(cfg, msg)


def is_localhost_url(url: str) -> bool:
    parsed = urlsplit(url.strip())
    return (parsed.hostname or "").lower() in {"localhost", "127.0.0.1", "::1"}

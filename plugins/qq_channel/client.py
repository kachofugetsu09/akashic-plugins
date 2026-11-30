"""QQ 开放平台官方机器人 HTTP 客户端。

1:1 转译自 Memoh qq/client.go + qq/send.go。
支持：
- OAuth2 access_token 缓存（提前 5 分钟刷新）+ 401 自动失效重试一次
- GET /gateway 获取 WebSocket 接入点
- C2C / 群聊 / 频道 文本消息发送（被动回复 msg_id + msg_seq 与主动消息）
- C2C 输入中提示（msg_type=6 input_notify）
- C2C / 群聊 媒体上传（图片/视频/语音/文件）与发送（msg_type=7）
- C2C 原生流式打字机消息（/v2/users/{openid}/stream_messages，input_mode=replace）
"""

from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass
import json
import re
import time
from typing import Any, Literal
from urllib.parse import urlsplit

import aiohttp

from .config import DEFAULT_API_BASE, DEFAULT_TOKEN_URL

QQ_MEDIA_IMAGE = 1
QQ_MEDIA_VIDEO = 2
QQ_MEDIA_VOICE = 3
QQ_MEDIA_FILE = 4

QQ_STREAM_GENERATING = 1
QQ_STREAM_DONE = 10

_UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)

TargetKind = Literal["c2c", "group", "channel"]


@dataclass(frozen=True, slots=True)
class QQTarget:
    kind: TargetKind
    target_id: str

    @property
    def canonical(self) -> str:
        return f"{self.kind}:{self.target_id}"


def parse_target(raw: str) -> QQTarget:
    """解析规范 QQ 目标格式：c2c:<openid> | group:<group_openid> | channel:<channel_id>。"""
    cleaned = raw.strip()
    if cleaned.startswith("qq:"):
        cleaned = cleaned[3:].strip()
    if cleaned.startswith("c2c:"):
        tid = cleaned[4:].strip()
        if not tid:
            raise ValueError("qq c2c 目标 ID 不能为空")
        if _UUID_RE.match(tid):
            raise ValueError("qq c2c 目标必须是 user_openid，不能是内部 UUID；请使用 c2c:<user_openid>")
        return QQTarget(kind="c2c", target_id=tid)
    if cleaned.startswith("group:"):
        tid = cleaned[6:].strip()
        if not tid:
            raise ValueError("qq group 目标 ID 不能为空")
        return QQTarget(kind="group", target_id=tid)
    if cleaned.startswith("channel:"):
        tid = cleaned[8:].strip()
        if not tid:
            raise ValueError("qq channel 目标 ID 不能为空")
        return QQTarget(kind="channel", target_id=tid)
    raise ValueError(f"不支持的 QQ 目标格式: {raw!r}（请使用 c2c:/group:/channel: 前缀）")


def supports_qq_voice_upload(filename: str, media_type: str) -> bool:
    lower_name = filename.strip().lower()
    if lower_name.endswith((".silk", ".slk", ".amr", ".wav", ".mp3")):
        return True
    lower_mime = media_type.strip().lower()
    return lower_mime in {"audio/silk", "audio/amr", "audio/wav", "audio/x-wav", "audio/mpeg", "audio/mp3"}


def _is_localhost_host(host: str) -> bool:
    lowered = host.lower().strip()
    return lowered in {"localhost", "127.0.0.1", "::1"}


def _validate_request_url(request_url: str) -> None:
    parsed = urlsplit(request_url)
    if parsed.scheme == "https" and parsed.hostname:
        return
    if parsed.scheme == "http" and parsed.hostname and _is_localhost_host(parsed.hostname):
        return
    raise ValueError(f"非法 QQ API 地址（仅允许 HTTPS 或本机回环测试）: {request_url}")


class QQAPIStatusError(RuntimeError):
    """QQ 开放平台非 2xx HTTP 错误。"""

    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code


class QQBotClient:
    """QQ 官方机器人异步 HTTP 客户端。"""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        *,
        app_id: str,
        client_secret: str,
        api_base: str = DEFAULT_API_BASE,
        token_url: str = DEFAULT_TOKEN_URL,
    ) -> None:
        self._session = session
        self._app_id = app_id.strip()
        self._client_secret = client_secret.strip()
        self._api_base = api_base.strip().rstrip("/")
        self._token_url = token_url.strip()
        self._token_lock = asyncio.Lock()
        self._token = ""
        self._expires_at = 0.0
        self._msg_seq: dict[str, int] = {}

    def clear_token(self) -> None:
        self._token = ""
        self._expires_at = 0.0

    def next_msg_seq(self, reply_to: str) -> int:
        key = reply_to.strip()
        if not key:
            return 1
        nxt = self._msg_seq.get(key, 0) + 1
        self._msg_seq[key] = nxt
        if len(self._msg_seq) > 1024:
            for old_key in list(self._msg_seq.keys())[:512]:
                self._msg_seq.pop(old_key, None)
        return nxt

    async def access_token(self) -> str:
        async with self._token_lock:
            if self._token and time.monotonic() < self._expires_at - 300.0:
                return self._token
            _validate_request_url(self._token_url)
            payload = {"appId": self._app_id, "clientSecret": self._client_secret}
            async with self._session.post(
                self._token_url,
                json=payload,
                headers={"Content-Type": "application/json"},
            ) as resp:
                raw = await resp.read()
                if not 200 <= resp.status < 300:
                    raise QQAPIStatusError(
                        resp.status,
                        f"QQ 获取 access_token 失败: status={resp.status} body={raw.decode('utf-8', errors='replace').strip()}",
                    )
            data = json.loads(raw.decode("utf-8"))
            if not isinstance(data, dict):
                raise RuntimeError("QQ token 响应格式异常")
            token = str(data.get("access_token", "") or "").strip()
            if not token:
                raise RuntimeError("QQ token 响应缺少 access_token")
            raw_exp = data.get("expires_in", 7200)
            try:
                expires_in = int(str(raw_exp).strip())
            except ValueError:
                expires_in = 7200
            if expires_in <= 0:
                expires_in = 7200
            self._token = token
            self._expires_at = time.monotonic() + float(expires_in)
            return self._token

    async def _do_json(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        request_url = f"{self._api_base}{path}"
        _validate_request_url(request_url)
        last_err: Exception | None = None
        for attempt in range(2):
            token = await self.access_token()
            headers = {
                "Content-Type": "application/json",
                "Authorization": f"QQBot {token}",
            }
            try:
                async with self._session.request(
                    method,
                    request_url,
                    json=payload,
                    headers=headers,
                ) as resp:
                    raw = await resp.read()
                    if not 200 <= resp.status < 300:
                        err = QQAPIStatusError(
                            resp.status,
                            f"QQ API 请求失败: {method} {path} status={resp.status} body={raw.decode('utf-8', errors='replace').strip()}",
                        )
                        if resp.status == 401 and attempt == 0:
                            self.clear_token()
                            last_err = err
                            continue
                        raise err
                if not raw.strip():
                    return {}
                parsed = json.loads(raw.decode("utf-8"))
                return parsed if isinstance(parsed, dict) else {}
            except QQAPIStatusError:
                raise
        assert last_err is not None
        raise last_err

    async def get_gateway_url(self) -> str:
        data = await self._do_json("GET", "/gateway")
        url = str(data.get("url", "") or "").strip()
        if not url:
            raise RuntimeError("QQ /gateway 响应缺少 url")
        return url

    async def send_text(
        self,
        target: QQTarget,
        text: str,
        *,
        reply_to: str = "",
        markdown: bool = False,
    ) -> str:
        cleaned = text.strip()
        if not cleaned:
            return ""
        reply_id = reply_to.strip()

        if target.kind == "channel":
            body: dict[str, Any] = {"content": cleaned}
            if reply_id:
                body["msg_id"] = reply_id
                body["message_reference"] = {"message_id": reply_id}
            resp = await self._do_json("POST", f"/channels/{target.target_id}/messages", body)
            return str(resp.get("id", "") or "")

        body = {}
        if markdown:
            body["markdown"] = {"content": cleaned}
            body["msg_type"] = 2
        else:
            body["content"] = cleaned
            body["msg_type"] = 0
        if reply_id:
            body["msg_id"] = reply_id
            body["msg_seq"] = self.next_msg_seq(reply_id)

        path = (
            f"/v2/users/{target.target_id}/messages"
            if target.kind == "c2c"
            else f"/v2/groups/{target.target_id}/messages"
        )
        resp = await self._do_json("POST", path, body)
        return str(resp.get("id", "") or "")

    async def send_input_hint(self, open_id: str, reply_to: str) -> None:
        if not open_id.strip() or not reply_to.strip():
            return
        body = {
            "msg_type": 6,
            "input_notify": {"input_type": 1, "input_second": 60},
            "msg_seq": self.next_msg_seq(reply_to),
            "msg_id": reply_to.strip(),
        }
        await self._do_json("POST", f"/v2/users/{open_id.strip()}/messages", body)

    async def upload_media(
        self,
        target: QQTarget,
        *,
        file_type: int,
        data: bytes,
        filename: str = "",
    ) -> str:
        if target.kind == "channel":
            raise ValueError("QQ 频道目标不支持官方富媒体上传接口")
        body: dict[str, Any] = {
            "file_type": file_type,
            "srv_send_msg": False,
            "file_data": base64.b64encode(data).decode("ascii"),
        }
        if file_type == QQ_MEDIA_FILE and filename.strip():
            body["file_name"] = filename.strip()
        path = (
            f"/v2/users/{target.target_id}/files"
            if target.kind == "c2c"
            else f"/v2/groups/{target.target_id}/files"
        )
        resp = await self._do_json("POST", path, body)
        file_info = str(resp.get("file_info", "") or "").strip()
        if not file_info:
            raise RuntimeError("QQ 媒体上传响应缺少 file_info")
        return file_info

    async def send_media(
        self,
        target: QQTarget,
        *,
        file_info: str,
        reply_to: str = "",
        caption: str = "",
    ) -> str:
        if target.kind == "channel":
            raise ValueError("QQ 频道目标不支持官方富媒体发送接口")
        body: dict[str, Any] = {
            "msg_type": 7,
            "media": {"file_info": file_info},
        }
        if caption.strip():
            body["content"] = caption.strip()
        if reply_to.strip():
            body["msg_id"] = reply_to.strip()
            body["msg_seq"] = self.next_msg_seq(reply_to)
        else:
            body["msg_seq"] = 1
        path = (
            f"/v2/users/{target.target_id}/messages"
            if target.kind == "c2c"
            else f"/v2/groups/{target.target_id}/messages"
        )
        resp = await self._do_json("POST", path, body)
        return str(resp.get("id", "") or "")

    async def send_stream_shard(
        self,
        *,
        open_id: str,
        reply_to: str,
        stream_msg_id: str,
        index: int,
        input_state: int,
        content_raw: str,
    ) -> dict[str, Any]:
        """发送 QQ C2C 流式消息分片（input_mode=replace 累积内容，容忍中间分片丢失）。"""
        body: dict[str, Any] = {
            "input_mode": "replace",
            "input_state": input_state,
            "index": index,
            "content_type": "markdown",
            "content_raw": content_raw,
            "msg_seq": self.next_msg_seq(reply_to),
        }
        if stream_msg_id.strip():
            body["stream_msg_id"] = stream_msg_id.strip()
        if reply_to.strip():
            body["msg_id"] = reply_to.strip()
        return await self._do_json("POST", f"/v2/users/{open_id.strip()}/stream_messages", body)

"""QQ 官方机器人 Akashic Channel v3 适配器。

1:1 转译自 Memoh qq/receive.go + qq/send.go，
支持 WebSocket 网关重连/心跳监督/Intent 降级、C2C/群聊/频道收发、
表情标签解码、输入中提示（input_notify）、附件受限下载与安全停机排空。
"""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import logging
from typing import Any
from urllib.parse import urlsplit

import aiohttp
import websockets
from websockets.exceptions import ConnectionClosed

from agent.plugin_composition.credentials import CredentialRef, ProviderClient
from plugins.channels.contract import (
    AttachmentKind,
    AttachmentRef,
    ChannelAdapter,
    ChannelCleanupFailure,
    ChannelFactoryContext,
    ChannelInboundMessage,
    ChannelPresentationPorts,
    ChannelReady,
    ChannelRuntimePorts,
    ControlResponseBodies,
    DeliveryStatus,
    InboundIdentity,
    ProviderDeliveryReceipt,
    ProviderDeliveryRequest,
    RawInbound,
    StopReceipt,
)

from .client import (
    QQ_MEDIA_FILE,
    QQ_MEDIA_IMAGE,
    QQ_MEDIA_VIDEO,
    QQ_MEDIA_VOICE,
    QQAPIStatusError,
    QQBotClient,
    QQTarget,
    parse_target,
    supports_qq_voice_upload,
)
from .config import QQChannelConfig
from .face_tags import parse_face_tags, split_text, strip_inline_markup

logger = logging.getLogger(__name__)

_CHANNEL = "qq"
_SEEN_LIMIT = 500
_MAX_ATTACHMENT_BYTES = 50 * 1024 * 1024
_MAX_ATTACHMENT_COUNT = 16
_MAX_CONCURRENT_INBOUND = 16
_TEXT_CHUNK_LIMIT = 2000

_INTENT_GUILD_MEMBERS = 1 << 1
_INTENT_PUBLIC_GUILD_MESSAGES = 1 << 30
_INTENT_GROUP_AND_C2C = 1 << 25

_INTENT_LEVELS: tuple[int, ...] = (
    _INTENT_PUBLIC_GUILD_MESSAGES | _INTENT_GROUP_AND_C2C,
    _INTENT_PUBLIC_GUILD_MESSAGES | _INTENT_GUILD_MEMBERS,
)
_RECONNECT_BACKOFFS: tuple[float, ...] = (1.0, 2.0, 5.0, 10.0, 30.0, 60.0, 300.0)


class _MessageDeduper:
    def __init__(self, limit: int) -> None:
        self._seen: set[str] = set()
        self._order: deque[str] = deque()
        self._limit = max(1, limit)

    def seen(self, value: str) -> bool:
        if value in self._seen:
            return True
        self._seen.add(value)
        self._order.append(value)
        while len(self._order) > self._limit:
            self._seen.discard(self._order.popleft())
        return False


@dataclass
class _GatewaySession:
    session_id: str = ""
    last_seq: int = 0
    intent_level: int = 0


def build_qq_channel(
    context: ChannelFactoryContext,
    *,
    create_client: Callable[[Mapping[str, CredentialRef]], Awaitable[ProviderClient]],
) -> ChannelAdapter:
    """构造无副作用的 QQ 官方机器人渠道适配器。"""
    if not isinstance(context, ChannelFactoryContext):
        raise TypeError("QQ channel factory 只接受 ChannelFactoryContext")
    if context.ingress is None:
        raise RuntimeError("QQ channel 需要 Core ingress")
    if context.identity is None:
        raise RuntimeError("QQ channel 需要 Core identity")
    if context.attachment_import is None:
        raise RuntimeError("QQ channel 需要 Core attachment import")
    return QQChannelAdapter(context, create_client=create_client)


def _is_localhost(host: str) -> bool:
    return host.lower().strip() in {"localhost", "127.0.0.1", "::1"}


def _validate_gateway_url(raw_url: str, *, allow_localhost: bool) -> str:
    parsed = urlsplit(raw_url.strip())
    host = (parsed.hostname or "").lower()
    if parsed.scheme == "wss" and host.endswith(".qq.com") and not parsed.username:
        return raw_url.strip()
    if allow_localhost and parsed.scheme in {"ws", "wss"} and _is_localhost(host) and not parsed.username:
        return raw_url.strip()
    raise ValueError("QQ 网关返回了不受信任的 WebSocket 地址")


def _validate_media_url(raw_url: str, *, allow_localhost: bool) -> str | None:
    cleaned = raw_url.strip()
    if cleaned.startswith("//"):
        cleaned = "https:" + cleaned
    parsed = urlsplit(cleaned)
    host = (parsed.hostname or "").lower()
    if not host or parsed.username or parsed.password:
        return None
    if parsed.scheme == "https" and (host.endswith(".qq.com") or host.endswith(".qpic.cn") or host.endswith(".myqcloud.com")):
        return cleaned
    if allow_localhost and parsed.scheme in {"http", "https"} and _is_localhost(host):
        return cleaned
    return None


def _parse_iso_timestamp(raw: str) -> datetime:
    cleaned = raw.strip()
    if cleaned:
        try:
            dt = datetime.fromisoformat(cleaned.replace("Z", "+00:00"))
            return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    return datetime.now(timezone.utc)


def _sanitize_inbound_text(text: str) -> str:
    return "".join(
        "\u2028" if ord(ch) in {10, 13} else " " if ord(ch) < 32 else ch
        for ch in text
    )


async def _read_bounded(resp: aiohttp.ClientResponse, max_bytes: int) -> bytes:
    buf = bytearray()
    async for chunk in resp.content.iter_chunked(65536):
        buf.extend(chunk)
        if len(buf) > max_bytes:
            raise ValueError(f"QQ 附件超过大小上限 ({max_bytes} 字节)")
    return bytes(buf)


class QQChannelAdapter:
    """QQ 开放平台 WebSocket 收件与 OpenAPI 出站适配器。"""

    name = _CHANNEL
    v3_inbound_identity = InboundIdentity.PROVIDER_MESSAGE_ID

    def __init__(
        self,
        context: ChannelFactoryContext,
        *,
        create_client: Callable[[Mapping[str, CredentialRef]], Awaitable[ProviderClient]],
    ) -> None:
        self._context = context
        self._binding_token = context.binding_token
        self._ingress = context.ingress
        self._identity = context.identity
        self._attachment_import = context.attachment_import
        self._attachment_read = context.attachment_read
        self._create_client = create_client
        self._config = QQChannelConfig.model_validate(context.config)
        self._allow_from = frozenset(item.strip() for item in self._config.allow_from if item.strip())
        self._allow_local_urls = _is_localhost(urlsplit(self._config.api_base).hostname or "")

        self._runtime: ChannelRuntimePorts | None = None
        self._presentation: ChannelPresentationPorts | None = None
        self._provider_client: ProviderClient | None = None
        self._http: aiohttp.ClientSession | None = None
        self._client: QQBotClient | None = None
        self._ws_task: asyncio.Task[None] | None = None
        self._inbound_tasks: set[asyncio.Task[None]] = set()
        self._inbound_sem = asyncio.Semaphore(_MAX_CONCURRENT_INBOUND)
        self._gateway_session = _GatewaySession()
        self._deduper = _MessageDeduper(_SEEN_LIMIT)
        self._last_reply_msg: dict[str, str] = {}

        self._admission_open = False
        self._started = False
        self._stopping = False
        self._stop_task: asyncio.Task[StopReceipt] | None = None

    def attach_runtime(self, ports: ChannelRuntimePorts) -> None:
        if self._runtime is not None:
            raise RuntimeError("QQ runtime 不能重复绑定")
        if ports.ingress is None or ports.identity is None:
            raise RuntimeError("QQ runtime 缺少 ingress 或 identity")
        self._runtime = ports

    def attach_presentation(self, ports: ChannelPresentationPorts) -> None:
        if self._presentation is not None:
            raise RuntimeError("QQ presentation 不能重复绑定")
        if ports.control is None:
            raise RuntimeError("QQ channel 缺少 control port")
        self._presentation = ports

    def open_admission(self) -> None:
        if self._stopping or self._runtime is None:
            raise RuntimeError("QQ channel 尚未准备好 admission")
        self._admission_open = True

    def close_admission(self) -> None:
        self._admission_open = False

    async def start(self) -> ChannelReady:
        if self._started or self._stopping:
            raise RuntimeError("QQ channel 已启动或正在停止")
        secret_ref = self._config.client_secret
        if secret_ref is None:
            raise RuntimeError("QQ channel 缺少 client_secret credential")
        try:
            self._provider_client = await self._create_client({"client_secret": secret_ref})
            secret = self._provider_client.credential(secret_ref)
            self._http = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=self._config.timeout_seconds),
                trust_env=True,
            )
            self._client = QQBotClient(
                self._http,
                app_id=self._config.app_id,
                client_secret=secret,
                api_base=self._config.api_base,
                token_url=self._config.token_url,
            )
            if self._context.spawn_owned is not None:
                self._ws_task = await self._context.spawn_owned(
                    self._receiver_loop(),
                    name="qq-bot-gateway",
                )
            else:
                self._ws_task = asyncio.create_task(self._receiver_loop(), name="qq-bot-gateway")
            self._started = True
            return ChannelReady(
                binding_token=self._binding_token,
                subscriptions=("qq.gateway.ws",),
                admission_open=False,
            )
        except BaseException:
            receipt = await self.stop()
            if not receipt.resources_closed:
                logger.error("QQ 启动后清理未完成: %s", receipt.failures)
            raise

    async def deliver(self, request: ProviderDeliveryRequest) -> ProviderDeliveryReceipt:
        if request.binding_token != self._binding_token:
            raise RuntimeError("QQ delivery binding token 不匹配")
        if not self._started or self._client is None:
            raise RuntimeError("QQ channel 尚未 start")

        try:
            target = parse_target(request.recipient)
            if not request.body.strip() and not request.attachments:
                return ProviderDeliveryReceipt(
                    request.delivery_id,
                    DeliveryStatus.REJECTED,
                    error="消息没有可发送正文或附件",
                )
            attachments = await self._read_attachments(request.attachments)
        except (TypeError, ValueError, RuntimeError) as error:
            return ProviderDeliveryReceipt(
                request.delivery_id,
                DeliveryStatus.REJECTED,
                error=f"QQ 发送准备失败: {error}",
            )

        reply_to = (request.reply_to or "").strip() or self._last_reply_msg.get(target.canonical, "")
        provider_ids: list[str] = []

        try:
            if request.body.strip():
                use_markdown = self._config.markdown_support and target.kind != "channel"
                text = request.body if use_markdown else strip_inline_markup(request.body)
                for chunk in split_text(text, _TEXT_CHUNK_LIMIT):
                    msg_id = await self._client.send_text(
                        target,
                        chunk,
                        reply_to=reply_to,
                        markdown=use_markdown,
                    )
                    if msg_id:
                        provider_ids.append(msg_id)

            for ref, data in attachments:
                msg_id = await self._send_attachment(target, ref, data, reply_to=reply_to)
                if msg_id:
                    provider_ids.append(msg_id)
        except (QQAPIStatusError, aiohttp.ClientError, OSError, TimeoutError, RuntimeError, ValueError) as error:
            return ProviderDeliveryReceipt(
                request.delivery_id,
                DeliveryStatus.FAILED,
                tuple(provider_ids),
                error=f"QQ 发送失败: {error}",
            )

        return ProviderDeliveryReceipt(
            request.delivery_id,
            DeliveryStatus.DELIVERED,
            tuple(provider_ids),
        )

    async def _send_attachment(
        self,
        target: QQTarget,
        ref: AttachmentRef,
        data: bytes,
        *,
        reply_to: str,
    ) -> str:
        assert self._client is not None
        if target.kind == "channel":
            raise ValueError("QQ 频道目标不支持发送附件")
        media_type = (ref.media_type or "").lower()
        filename = ref.filename or ref.artifact_id
        if ref.kind is AttachmentKind.IMAGE:
            file_type = QQ_MEDIA_IMAGE
        elif media_type.startswith("video/"):
            file_type = QQ_MEDIA_VIDEO
        elif media_type.startswith("audio/"):
            if not supports_qq_voice_upload(filename, media_type):
                raise ValueError("QQ 语音附件仅支持 SILK/AMR/WAV/MP3 格式")
            file_type = QQ_MEDIA_VOICE
        else:
            file_type = QQ_MEDIA_FILE
        file_info = await self._client.upload_media(
            target,
            file_type=file_type,
            data=data,
            filename=filename if file_type == QQ_MEDIA_FILE else "",
        )
        return await self._client.send_media(target, file_info=file_info, reply_to=reply_to)

    async def stop(self) -> StopReceipt:
        self._stopping = True
        self._admission_open = False
        if self._stop_task is None:
            self._stop_task = asyncio.create_task(self._stop(), name=f"{self.name}-channel-stop")
        return await asyncio.shield(self._stop_task)

    async def _stop(self) -> StopReceipt:
        self._stopping = True
        self._admission_open = False
        failures: list[ChannelCleanupFailure] = []

        task = self._ws_task
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except BaseException as error:
                failures.append(self._cleanup_failure("gateway_task", error))
            self._ws_task = None

        # 取消并等待所有在途入站派发任务结束，再释放 HTTP 与凭据
        in_flight = list(self._inbound_tasks)
        for t in in_flight:
            t.cancel()
        if in_flight:
            results = await asyncio.gather(*in_flight, return_exceptions=True)
            for res in results:
                if isinstance(res, BaseException) and not isinstance(res, asyncio.CancelledError):
                    failures.append(self._cleanup_failure("inbound_task", res))
            self._inbound_tasks.clear()

        http = self._http
        if http is not None:
            try:
                await http.close()
            except BaseException as error:
                failures.append(self._cleanup_failure("http_session", error))
            else:
                self._http = None
                self._client = None

        provider = self._provider_client
        if provider is not None and self._http is None:
            try:
                await provider.aclose()
            except BaseException as error:
                failures.append(self._cleanup_failure("provider", error))
            else:
                self._provider_client = None

        self._started = False
        if failures or self._http is not None or self._provider_client is not None:
            self._stop_task = None
            return StopReceipt(self._binding_token, resources_closed=False, failures=tuple(failures))
        return StopReceipt(self._binding_token, resources_closed=True)

    def _cleanup_failure(self, resource: str, error: BaseException) -> ChannelCleanupFailure:
        return ChannelCleanupFailure(
            stage="adapter",
            plugin_id="qq_channel",
            generation_id=self._context.generation_id,
            binding_token=self._binding_token,
            resource=resource,
            error_type=type(error).__name__,
            message=str(error) or type(error).__name__,
            retry_action="再次调用 QQ channel.stop()",
        )

    async def _receiver_loop(self) -> None:
        attempt = 0
        while not self._stopping:
            healthy = False
            try:
                healthy = await self._serve_connection()
            except asyncio.CancelledError:
                raise
            except BaseException as error:
                logger.warning("QQ WebSocket 网关断开，准备重连: %s", type(error).__name__)
            if self._stopping:
                return
            if healthy:
                attempt = 0
            delay = _RECONNECT_BACKOFFS[min(attempt, len(_RECONNECT_BACKOFFS) - 1)]
            attempt += 1
            await asyncio.sleep(delay)

    async def _serve_connection(self) -> bool:
        assert self._client is not None
        raw_gateway_url = await self._client.get_gateway_url()
        gateway_url = _validate_gateway_url(raw_gateway_url, allow_localhost=self._allow_local_urls)
        healthy = False
        heartbeat_task: asyncio.Task[None] | None = None
        try:
            async with websockets.connect(gateway_url, open_timeout=15.0) as ws:
                try:
                    async for raw_frame in ws:
                        if self._stopping:
                            return healthy
                        frame = json.loads(raw_frame)
                        if not isinstance(frame, dict):
                            continue
                        seq = frame.get("s")
                        if isinstance(seq, int) and seq > 0:
                            self._gateway_session.last_seq = seq
                        op = frame.get("op")
                        data = frame.get("d")
                        event_type = str(frame.get("t", "") or "")

                        if op == 10:
                            await self._send_identify_or_resume(ws)
                            interval_ms = 30000
                            if isinstance(data, dict) and isinstance(data.get("heartbeat_interval"), (int, float)):
                                interval_ms = max(5000, int(data["heartbeat_interval"]))
                            if heartbeat_task is not None:
                                heartbeat_task.cancel()
                            heartbeat_task = asyncio.create_task(
                                self._heartbeat_loop(ws, interval_ms / 1000.0),
                                name="qq-bot-heartbeat",
                            )
                        elif op == 0:
                            if event_type == "READY" and isinstance(data, dict):
                                sid = str(data.get("session_id", "") or "").strip()
                                if sid:
                                    self._gateway_session.session_id = sid
                                healthy = True
                            elif event_type == "RESUMED":
                                healthy = True
                            elif event_type in {
                                "C2C_MESSAGE_CREATE",
                                "GROUP_AT_MESSAGE_CREATE",
                                "AT_MESSAGE_CREATE",
                            } and isinstance(data, dict):
                                self._spawn_inbound(event_type, data)
                        elif op == 7:
                            logger.info("QQ 网关要求重连 (op=7)")
                            return healthy
                        elif op == 9:
                            self._gateway_session.session_id = ""
                            self._gateway_session.last_seq = 0
                            logger.warning("QQ 会话无效 (op=9)，将重新鉴权")
                            return healthy
                        elif op == 11:
                            continue
                finally:
                    if heartbeat_task is not None:
                        heartbeat_task.cancel()
                        try:
                            await heartbeat_task
                        except asyncio.CancelledError:
                            pass
        except ConnectionClosed as closed:
            code = closed.rcvd.code if closed.rcvd is not None else 0
            if code == 4004:
                self._client.clear_token()
            elif code in {4006, 4007, 4009}:
                self._gateway_session.session_id = ""
                self._gateway_session.last_seq = 0
            elif code in {4914, 4915}:
                self._gateway_session.session_id = ""
                self._gateway_session.last_seq = 0
                if self._gateway_session.intent_level < len(_INTENT_LEVELS) - 1:
                    self._gateway_session.intent_level += 1
                    logger.warning(
                        "QQ Intent 被拒 (code=%d)，自动降级到 intent_level=%d",
                        code,
                        self._gateway_session.intent_level,
                    )
            return healthy
        return healthy

    def _spawn_inbound(self, event_type: str, data: dict[str, Any]) -> None:
        if self._stopping:
            return
        task = asyncio.create_task(
            self._handle_dispatch_guarded(event_type, data),
            name=f"qq-inbound-{event_type.lower()}",
        )
        self._inbound_tasks.add(task)
        task.add_done_callback(self._inbound_tasks.discard)

    async def _handle_dispatch_guarded(self, event_type: str, data: dict[str, Any]) -> None:
        async with self._inbound_sem:
            try:
                await self._handle_dispatch_event(event_type, data)
            except asyncio.CancelledError:
                raise
            except BaseException as error:
                logger.exception("QQ 入站事件处理失败 (%s): %s", event_type, error)

    async def _send_identify_or_resume(self, ws: Any) -> None:
        assert self._client is not None
        token = await self._client.access_token()
        if self._gateway_session.session_id and self._gateway_session.last_seq > 0:
            await ws.send(
                json.dumps(
                    {
                        "op": 6,
                        "d": {
                            "token": f"QQBot {token}",
                            "session_id": self._gateway_session.session_id,
                            "seq": self._gateway_session.last_seq,
                        },
                    }
                )
            )
            return
        level = max(0, min(self._gateway_session.intent_level, len(_INTENT_LEVELS) - 1))
        self._gateway_session.intent_level = level
        await ws.send(
            json.dumps(
                {
                    "op": 2,
                    "d": {
                        "token": f"QQBot {token}",
                        "intents": _INTENT_LEVELS[level],
                        "shard": [0, 1],
                    },
                }
            )
        )

    async def _heartbeat_loop(self, ws: Any, interval_s: float) -> None:
        try:
            while not self._stopping:
                await asyncio.sleep(interval_s)
                await ws.send(json.dumps({"op": 1, "d": self._gateway_session.last_seq or None}))
        except asyncio.CancelledError:
            raise
        except BaseException:
            # 心跳发送失败时主动关闭 WS，驱动外层重连
            try:
                await ws.close()
            except BaseException:
                pass

    async def _handle_dispatch_event(self, event_type: str, data: dict[str, Any]) -> None:
        msg_id = str(data.get("id", "") or "").strip()
        if not msg_id:
            return

        sender_id = ""
        recipient = ""
        metadata: dict[str, Any] = {"event_type": event_type}

        if event_type == "C2C_MESSAGE_CREATE":
            author = data.get("author")
            if not isinstance(author, dict):
                return
            sender_id = str(author.get("user_openid", "") or "").strip()
            if not sender_id:
                return
            recipient = f"c2c:{sender_id}"
            metadata["is_mentioned"] = False
            metadata["user_openid"] = sender_id
            union_openid = str(author.get("union_openid", "") or "").strip()
            if union_openid:
                metadata["union_openid"] = union_openid
        elif event_type == "GROUP_AT_MESSAGE_CREATE":
            author = data.get("author")
            if not isinstance(author, dict):
                return
            sender_id = str(author.get("member_openid", "") or "").strip()
            group_openid = str(data.get("group_openid", "") or "").strip()
            if not sender_id or not group_openid:
                return
            recipient = f"group:{group_openid}"
            metadata["is_mentioned"] = True
            metadata["group_openid"] = group_openid
        elif event_type == "AT_MESSAGE_CREATE":
            author = data.get("author")
            if not isinstance(author, dict):
                return
            sender_id = str(author.get("id", "") or "").strip()
            channel_id = str(data.get("channel_id", "") or "").strip()
            if not sender_id or not channel_id:
                return
            recipient = f"channel:{channel_id}"
            metadata["is_mentioned"] = True
            metadata["channel_id"] = channel_id
            guild_id = str(data.get("guild_id", "") or "").strip()
            if guild_id:
                metadata["guild_id"] = guild_id
            username = str(author.get("username", "") or "").strip()
            if username:
                metadata["username"] = username
        else:
            return

        if self._allow_from and sender_id not in self._allow_from:
            logger.warning("[qq] 拒绝未授权用户: %s", sender_id)
            return
        if self._deduper.seen(f"{recipient}:{msg_id}"):
            return

        self._last_reply_msg[recipient] = msg_id

        if not self._admission_open:
            if self._client is not None:
                try:
                    await self._client.send_text(
                        parse_target(recipient),
                        "服务正在启动或停止，这条消息尚未接收，请稍后重新发送。",
                        reply_to=msg_id,
                    )
                except BaseException:
                    pass
            return

        raw_content = str(data.get("content", "") or "").strip()
        content = parse_face_tags(raw_content)
        ref_obj = data.get("message_reference")
        if isinstance(ref_obj, dict) and str(ref_obj.get("message_id", "") or "").strip():
            metadata["reply_to_message_id"] = str(ref_obj["message_id"]).strip()

        attachments = await self._import_attachments(data.get("attachments"))
        if not self._admission_open or self._stopping:
            return
        if not content and attachments:
            first = attachments[0]
            content = "[图片]" if first.kind is AttachmentKind.IMAGE else f"[文件: {first.filename or 'attachment'}]"
        if not content and not attachments:
            return

        timestamp = _parse_iso_timestamp(str(data.get("timestamp", "") or ""))
        raw = RawInbound(
            message_id=msg_id,
            provider_identity=sender_id,
            recipient=recipient,
            message=ChannelInboundMessage(
                channel=_CHANNEL,
                sender=sender_id,
                chat_id=recipient,
                content=_sanitize_inbound_text(content),
                timestamp=timestamp,
                metadata=metadata,
                attachments=tuple(attachments),
            ),
        )

        command = content.strip().split(maxsplit=1)[0] if content.strip() else ""
        if command == "/stop" and self._presentation is not None:
            control = self._presentation.control
            if control is None:
                raise RuntimeError("QQ control port 未绑定")
            await control.interrupt(
                raw,
                response_bodies=ControlResponseBodies(
                    interrupted="已中断当前回复。",
                    idle="当前没有运行中的回复。",
                ),
            )
            return

        if event_type == "C2C_MESSAGE_CREATE" and self._config.enable_input_hint and self._client is not None:
            try:
                await self._client.send_input_hint(sender_id, msg_id)
            except BaseException:
                pass

        ingress = self._ingress
        if ingress is None:
            raise RuntimeError("QQ ingress 未绑定")
        await ingress.admit(raw)

    async def _import_attachments(self, raw_items: object) -> list[AttachmentRef]:
        if not isinstance(raw_items, list) or self._http is None or self._attachment_import is None:
            return []
        imported: list[AttachmentRef] = []
        for item in raw_items[:_MAX_ATTACHMENT_COUNT]:
            if not isinstance(item, dict):
                continue
            ct = str(item.get("content_type", "") or "").strip().lower()
            filename = str(item.get("filename", "") or "").strip()
            voice_wav = str(item.get("voice_wav_url", "") or "").strip()
            raw_url = voice_wav if ((ct.startswith("audio/") or voice_wav) and voice_wav) else str(item.get("url", "") or "")
            url = _validate_media_url(raw_url, allow_localhost=self._allow_local_urls)
            if not url:
                continue
            kind = AttachmentKind.IMAGE if ct.startswith("image/") else AttachmentKind.FILE
            media_type = ct or ("image/jpeg" if kind is AttachmentKind.IMAGE else "application/octet-stream")
            try:
                async with self._http.get(url, allow_redirects=False) as resp:
                    if resp.status != 200:
                        continue
                    data = await _read_bounded(resp, _MAX_ATTACHMENT_BYTES)
                ref = await self._attachment_import.import_bytes(
                    data,
                    kind=kind,
                    filename=filename or ("image.jpg" if kind is AttachmentKind.IMAGE else "attachment"),
                    media_type=media_type,
                )
                imported.append(ref)
            except BaseException as error:
                logger.warning("QQ 附件下载失败: %s", type(error).__name__)
        return imported

    async def _read_attachments(
        self,
        refs: tuple[AttachmentRef, ...],
    ) -> list[tuple[AttachmentRef, bytes]]:
        if len(refs) > _MAX_ATTACHMENT_COUNT:
            raise ValueError("QQ 附件数量超过上限")
        reader = self._attachment_read
        if refs and reader is None:
            raise RuntimeError("QQ outbound 缺少 attachment_read")
        result: list[tuple[AttachmentRef, bytes]] = []
        for ref in refs:
            assert reader is not None
            lease = await reader.acquire(ref)
            try:
                if lease.ref != ref:
                    raise RuntimeError("QQ attachment lease ref 不匹配")
                data = await lease.read_bytes(max_bytes=max(ref.size_bytes, 1))
                if len(data) != ref.size_bytes:
                    raise ValueError("QQ attachment size 不匹配")
                if hashlib.sha256(data).hexdigest() != ref.sha256:
                    raise ValueError("QQ attachment sha256 不匹配")
                result.append((ref, data))
            finally:
                await lease.aclose()
        return result

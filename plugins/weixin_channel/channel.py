"""微信个人号（iLink ClawBot）Akashic Channel v3 适配器。

1:1 转译自 Memoh weixin/weixin.go + weixin/inbound.go + weixin/outbound.go，
并本地化接入 Akashic ChannelAdapter / AttachmentImport / Control / ContextTokenCache。
"""

from __future__ import annotations

import asyncio
import base64
from collections import deque
from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime, timezone
import hashlib
import logging
from typing import Any, cast

import aiohttp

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
    ILinkClient,
    ILinkConfig,
    ITEM_TYPE_FILE,
    ITEM_TYPE_IMAGE,
    ITEM_TYPE_TEXT,
    ITEM_TYPE_VIDEO,
    ITEM_TYPE_VOICE,
    SESSION_EXPIRED_ERRCODE,
    TYPING_STATUS_CANCEL,
    TYPING_STATUS_TYPING,
    UPLOAD_MEDIA_FILE,
    UPLOAD_MEDIA_IMAGE,
    UPLOAD_MEDIA_VIDEO,
)
from .config import WeixinChannelConfig
from .context_cache import ContextTokenCache, bot_scope_for_token
from .crypto import download_cdn_bytes
from .markdown_filter import filter_markdown, split_text

logger = logging.getLogger(__name__)

_CHANNEL = "weixin"
_SEEN_LIMIT = 500
_MAX_ATTACHMENT_BYTES = 50 * 1024 * 1024
_MAX_ATTACHMENT_COUNT = 16
_TEXT_CHUNK_LIMIT = 4000


class _MessageDeduper:
    """长轮询消息去重窗口。"""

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


def build_weixin_channel(
    context: ChannelFactoryContext,
    *,
    create_client: Callable[[Mapping[str, CredentialRef]], Awaitable[ProviderClient]],
) -> ChannelAdapter:
    """构造无副作用的微信 iLink 渠道适配器。"""
    if not isinstance(context, ChannelFactoryContext):
        raise TypeError("Weixin channel factory 只接受 ChannelFactoryContext")
    if context.ingress is None:
        raise RuntimeError("Weixin channel 需要 Core ingress")
    if context.identity is None:
        raise RuntimeError("Weixin channel 需要 Core identity")
    if context.attachment_import is None:
        raise RuntimeError("Weixin channel 需要 Core attachment import")
    return WeixinChannelAdapter(context, create_client=create_client)


def _resolve_image_aes_key(img: Mapping[str, Any]) -> str:
    hex_key = str(img.get("aeskey", "") or "").strip()
    if hex_key:
        try:
            return base64.b64encode(bytes.fromhex(hex_key)).decode("ascii")
        except ValueError:
            pass
    media = img.get("media")
    if isinstance(media, Mapping):
        return str(media.get("aes_key", "") or "").strip()
    return ""


def _extract_reply_prefix(item_list: list[dict[str, Any]]) -> tuple[str, str]:
    """提取微信引用消息上下文（1:1 对应 Memoh extractReplyRef）。"""
    for item in item_list:
        ref = item.get("ref_msg")
        if not isinstance(ref, dict):
            continue
        sender = str(ref.get("title", "") or "").strip()
        ref_item = ref.get("message_item")
        ref_msg_id = ""
        preview = ""
        if isinstance(ref_item, dict):
            ref_msg_id = str(ref_item.get("msg_id", "") or "").strip()
            ref_type = ref_item.get("type")
            if ref_type == ITEM_TYPE_TEXT and isinstance(ref_item.get("text_item"), dict):
                preview = str(ref_item["text_item"].get("text", "") or "").strip()
            elif ref_type == ITEM_TYPE_VOICE and isinstance(ref_item.get("voice_item"), dict):
                preview = str(ref_item["voice_item"].get("text", "") or "").strip()
        if len(preview) > 200:
            preview = preview[:200] + "..."
        if preview or sender:
            header = f"[引用 {sender}]" if sender else "[引用消息]"
            return (f"{header} {preview}".strip(), ref_msg_id)
    return ("", "")


def _sanitize_inbound_text(text: str) -> str:
    return "".join(
        "\u2028" if ord(ch) in {10, 13} else " " if ord(ch) < 32 else ch
        for ch in text
    )


class WeixinChannelAdapter:
    """微信个人号 iLink 长轮询收件与出站发送适配器。"""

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
        self._config = WeixinChannelConfig.model_validate(context.config)
        self._allow_from = frozenset(item.strip() for item in self._config.allow_from if item.strip())
        self._store_path = (context.data_root / "context_tokens.json") if context.data_root is not None else None
        self._context_cache = ContextTokenCache(store_path=self._store_path)

        self._runtime: ChannelRuntimePorts | None = None
        self._presentation: ChannelPresentationPorts | None = None
        self._provider_client: ProviderClient | None = None
        self._http: aiohttp.ClientSession | None = None
        self._ilink: ILinkClient | None = None
        self._ilink_cfg: ILinkConfig | None = None
        self._poll_task: asyncio.Task[None] | None = None
        self._typing_tickets: dict[str, str] = {}
        self._deduper = _MessageDeduper(_SEEN_LIMIT)
        self._admission_open = False
        self._started = False
        self._stopping = False
        self._stop_task: asyncio.Task[StopReceipt] | None = None

    def attach_runtime(self, ports: ChannelRuntimePorts) -> None:
        if self._runtime is not None:
            raise RuntimeError("Weixin runtime 不能重复绑定")
        if ports.ingress is None or ports.identity is None:
            raise RuntimeError("Weixin runtime 缺少 ingress 或 identity")
        self._runtime = ports

    def attach_presentation(self, ports: ChannelPresentationPorts) -> None:
        if self._presentation is not None:
            raise RuntimeError("Weixin presentation 不能重复绑定")
        if ports.control is None:
            raise RuntimeError("Weixin channel 缺少 control port")
        self._presentation = ports

    def open_admission(self) -> None:
        if self._stopping or self._runtime is None:
            raise RuntimeError("Weixin channel 尚未准备好 admission")
        self._admission_open = True

    def close_admission(self) -> None:
        self._admission_open = False

    async def start(self) -> ChannelReady:
        if self._started or self._stopping:
            raise RuntimeError("Weixin channel 已启动或正在停止")
        token_ref = self._config.token
        if token_ref is None:
            raise RuntimeError("Weixin channel 缺少 token credential")
        try:
            self._provider_client = await self._create_client({"token": token_ref})
            token = self._provider_client.credential(token_ref)
            self._context_cache = ContextTokenCache(
                store_path=self._store_path,
                bot_scope=bot_scope_for_token(token),
            )
            self._ilink_cfg = ILinkConfig(
                token=token,
                base_url=self._config.base_url.rstrip("/"),
                cdn_base_url=self._config.cdn_base_url.rstrip("/"),
                poll_timeout_seconds=self._config.poll_timeout_seconds,
                enable_typing=self._config.enable_typing,
            )
            self._http = aiohttp.ClientSession(trust_env=True)
            self._ilink = ILinkClient(self._http)
            if self._context.spawn_owned is not None:
                self._poll_task = await self._context.spawn_owned(
                    self._poll_loop(),
                    name="weixin-ilink-poll",
                )
            else:
                self._poll_task = asyncio.create_task(self._poll_loop(), name="weixin-ilink-poll")
            self._started = True
            return ChannelReady(
                binding_token=self._binding_token,
                subscriptions=("weixin.ilink.getupdates",),
                admission_open=False,
            )
        except BaseException:
            receipt = await self.stop()
            if not receipt.resources_closed:
                logger.error("Weixin 启动后清理未完成: %s", receipt.failures)
            raise

    async def deliver(self, request: ProviderDeliveryRequest) -> ProviderDeliveryReceipt:
        if request.binding_token != self._binding_token:
            raise RuntimeError("Weixin delivery binding token 不匹配")
        if not self._started or self._ilink is None or self._ilink_cfg is None:
            raise RuntimeError("Weixin channel 尚未 start")

        target = request.recipient.strip()
        if target.startswith("weixin:"):
            target = target[len("weixin:") :].strip()
        if not target:
            return ProviderDeliveryReceipt(
                request.delivery_id,
                DeliveryStatus.REJECTED,
                error="微信目标 user_id 不能为空",
            )
        if not request.body.strip() and not request.attachments:
            return ProviderDeliveryReceipt(
                request.delivery_id,
                DeliveryStatus.REJECTED,
                error="消息没有可发送正文或附件",
            )

        meta_ctx = str(request.metadata.get("context_token", "") or "").strip()
        context_token = meta_ctx or (self._context_cache.get(target) or "")
        if not context_token:
            return ProviderDeliveryReceipt(
                request.delivery_id,
                DeliveryStatus.REJECTED,
                error="缺少微信 context_token，请先从微信给机器人发一条消息以建立回复上下文",
            )

        try:
            attachments = await self._read_attachments(request.attachments)
        except (TypeError, ValueError, RuntimeError) as error:
            return ProviderDeliveryReceipt(
                request.delivery_id,
                DeliveryStatus.REJECTED,
                error=f"微信附件准备失败: {error}",
            )

        provider_ids: list[str] = []
        try:
            if request.body.strip():
                filtered = filter_markdown(request.body)
                for chunk in split_text(filtered, _TEXT_CHUNK_LIMIT):
                    msg_id = await self._ilink.send_text(
                        self._ilink_cfg,
                        target=target,
                        context_token=context_token,
                        text=chunk,
                    )
                    if msg_id:
                        provider_ids.append(msg_id)
            for ref, data in attachments:
                if ref.kind is AttachmentKind.IMAGE:
                    msg_id = await self._ilink.send_media_bytes(
                        self._ilink_cfg,
                        target=target,
                        context_token=context_token,
                        data=data,
                        upload_type=UPLOAD_MEDIA_IMAGE,
                        item_type=ITEM_TYPE_IMAGE,
                    )
                elif (ref.media_type or "").lower().startswith("video/"):
                    msg_id = await self._ilink.send_media_bytes(
                        self._ilink_cfg,
                        target=target,
                        context_token=context_token,
                        data=data,
                        upload_type=UPLOAD_MEDIA_VIDEO,
                        item_type=ITEM_TYPE_VIDEO,
                    )
                else:
                    msg_id = await self._ilink.send_media_bytes(
                        self._ilink_cfg,
                        target=target,
                        context_token=context_token,
                        data=data,
                        upload_type=UPLOAD_MEDIA_FILE,
                        item_type=ITEM_TYPE_FILE,
                        filename=ref.filename or ref.artifact_id,
                    )
                if msg_id:
                    provider_ids.append(msg_id)
        except (aiohttp.ClientError, OSError, TimeoutError, RuntimeError, ValueError) as error:
            return ProviderDeliveryReceipt(
                request.delivery_id,
                DeliveryStatus.FAILED,
                tuple(provider_ids),
                error=f"微信发送失败: {error}",
            )
        finally:
            await self._cancel_typing(target)

        return ProviderDeliveryReceipt(
            request.delivery_id,
            DeliveryStatus.DELIVERED,
            tuple(provider_ids),
        )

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

        task = self._poll_task
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except BaseException as error:
                failures.append(self._cleanup_failure("poll_task", error))
            self._poll_task = None

        if self._ilink is not None and self._ilink_cfg is not None:
            try:
                await self._ilink.notify_stop(self._ilink_cfg)
            except BaseException as error:
                logger.warning("微信 notifystop 失败（忽略）: %s", error)

        http = self._http
        if http is not None:
            try:
                await http.close()
            except BaseException as error:
                failures.append(self._cleanup_failure("http_session", error))
            else:
                self._http = None
                self._ilink = None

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
            plugin_id="weixin_channel",
            generation_id=self._context.generation_id,
            binding_token=self._binding_token,
            resource=resource,
            error_type=type(error).__name__,
            message=str(error) or type(error).__name__,
            retry_action="再次调用 Weixin channel.stop()",
        )

    async def _poll_loop(self) -> None:
        assert self._ilink is not None and self._ilink_cfg is not None
        try:
            await self._ilink.notify_start(self._ilink_cfg)
        except asyncio.CancelledError:
            raise
        except BaseException as error:
            logger.warning("微信 notifystart 失败（不影响轮询）: %s", error)

        get_updates_buf = ""
        consecutive_failures = 0

        while not self._stopping:
            try:
                resp = await self._ilink.get_updates(self._ilink_cfg, get_updates_buf)
            except asyncio.CancelledError:
                raise
            except BaseException as error:
                consecutive_failures += 1
                logger.warning("微信 getupdates 异常 (连续第 %d 次): %s", consecutive_failures, error)
                delay = 30.0 if consecutive_failures >= 3 else 2.0
                if consecutive_failures >= 3:
                    consecutive_failures = 0
                await asyncio.sleep(delay)
                continue

            ret = resp.get("ret", 0) or 0
            errcode = resp.get("errcode", 0) or 0
            if ret != 0 or errcode != 0:
                if errcode == SESSION_EXPIRED_ERRCODE or ret == SESSION_EXPIRED_ERRCODE:
                    logger.error("微信 iLink 会话已过期 (errcode=-14)，暂停轮询 1 小时，请重新扫码绑定")
                    consecutive_failures = 0
                    await asyncio.sleep(3600.0)
                    continue
                consecutive_failures += 1
                logger.warning(
                    "微信 getupdates 返回错误: ret=%s errcode=%s errmsg=%s",
                    ret,
                    errcode,
                    resp.get("errmsg", ""),
                )
                delay = 30.0 if consecutive_failures >= 3 else 2.0
                if consecutive_failures >= 3:
                    consecutive_failures = 0
                await asyncio.sleep(delay)
                continue

            consecutive_failures = 0
            next_buf = resp.get("get_updates_buf")
            if isinstance(next_buf, str) and next_buf:
                get_updates_buf = next_buf

            msgs = resp.get("msgs")
            if isinstance(msgs, list):
                for raw_msg in msgs:
                    if not isinstance(raw_msg, dict):
                        continue
                    try:
                        await self._handle_message(raw_msg)
                    except asyncio.CancelledError:
                        raise
                    except BaseException as error:
                        logger.exception("微信单条入站消息处理失败（继续处理后续消息）: %s", error)

    async def _handle_message(self, msg: dict[str, Any]) -> None:
        from_user_id = str(msg.get("from_user_id", "") or "").strip()
        if not from_user_id:
            return
        if self._allow_from and from_user_id not in self._allow_from:
            logger.warning("[weixin] 拒绝未授权用户: %s", from_user_id)
            return

        context_token = str(msg.get("context_token", "") or "").strip()
        if context_token:
            self._context_cache.put(from_user_id, context_token)

        raw_msg_id = str(msg.get("message_id", "") or "0").strip() or "0"
        seq = msg.get("seq")
        message_id = f"{raw_msg_id}:{seq}" if isinstance(seq, int) and seq > 0 else raw_msg_id
        if self._deduper.seen(f"{from_user_id}:{message_id}"):
            return

        if not self._admission_open:
            if context_token and self._ilink is not None and self._ilink_cfg is not None:
                try:
                    await self._ilink.send_text(
                        self._ilink_cfg,
                        target=from_user_id,
                        context_token=context_token,
                        text="服务正在启动或停止，这条消息尚未接收，请稍后重新发送。",
                    )
                except BaseException:
                    pass
            return

        item_list_raw = msg.get("item_list")
        item_list = [i for i in item_list_raw if isinstance(i, dict)] if isinstance(item_list_raw, list) else []
        text_parts: list[str] = []
        attachments: list[AttachmentRef] = []

        for item in item_list:
            item_type = item.get("type")
            if item_type == ITEM_TYPE_TEXT:
                ti = item.get("text_item")
                if isinstance(ti, dict):
                    t = str(ti.get("text", "") or "").strip()
                    if t:
                        text_parts.append(t)
            elif item_type == ITEM_TYPE_IMAGE:
                ref = await self._import_image(item)
                if ref is not None:
                    attachments.append(ref)
            elif item_type == ITEM_TYPE_VOICE:
                vi = item.get("voice_item")
                if isinstance(vi, dict):
                    stt = str(vi.get("text", "") or "").strip()
                    media = vi.get("media")
                    has_media = isinstance(media, dict) and bool(
                        str(media.get("encrypt_query_param", "") or "").strip()
                        or str(media.get("full_url", "") or "").strip()
                    )
                    if stt and not has_media:
                        text_parts.append(stt)
                    elif has_media and isinstance(media, dict):
                        ref = await self._import_generic_media(
                            cast(Mapping[str, Any], media),
                            kind=AttachmentKind.FILE,
                            filename="voice.silk",
                            media_type="audio/silk",
                        )
                        if ref is not None:
                            attachments.append(ref)
                        if stt:
                            text_parts.append(stt)
            elif item_type == ITEM_TYPE_FILE:
                fi = item.get("file_item")
                if isinstance(fi, dict) and isinstance(fi.get("media"), dict):
                    fname = str(fi.get("file_name", "") or "file").strip() or "file"
                    ref = await self._import_generic_media(
                        fi["media"],
                        kind=AttachmentKind.FILE,
                        filename=fname,
                        media_type="application/octet-stream",
                    )
                    if ref is not None:
                        attachments.append(ref)
            elif item_type == ITEM_TYPE_VIDEO:
                vid = item.get("video_item")
                if isinstance(vid, dict) and isinstance(vid.get("media"), dict):
                    ref = await self._import_generic_media(
                        vid["media"],
                        kind=AttachmentKind.FILE,
                        filename="video.mp4",
                        media_type="video/mp4",
                    )
                    if ref is not None:
                        attachments.append(ref)

        reply_prefix, ref_msg_id = _extract_reply_prefix(item_list)
        content = "\n".join(text_parts).strip()
        if reply_prefix:
            content = f"{reply_prefix}\n{content}".strip() if content else reply_prefix
        if not content and attachments:
            first = attachments[0]
            content = "[图片]" if first.kind is AttachmentKind.IMAGE else f"[文件: {first.filename or 'attachment'}]"
        if not content and not attachments:
            return

        create_ms = msg.get("create_time_ms")
        timestamp = datetime.now(timezone.utc)
        if isinstance(create_ms, (int, float)) and create_ms > 0:
            try:
                timestamp = datetime.fromtimestamp(float(create_ms) / 1000.0, tz=timezone.utc)
            except (OverflowError, OSError, ValueError):
                timestamp = datetime.now(timezone.utc)

        metadata: dict[str, Any] = {
            "session_id": str(msg.get("session_id", "") or "").strip(),
        }
        if context_token:
            metadata["context_token"] = context_token
        if ref_msg_id:
            metadata["reply_to_message_id"] = ref_msg_id

        raw = RawInbound(
            message_id=message_id,
            provider_identity=from_user_id,
            recipient=from_user_id,
            message=ChannelInboundMessage(
                channel=_CHANNEL,
                sender=from_user_id,
                chat_id=from_user_id,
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
                raise RuntimeError("Weixin control port 未绑定")
            await control.interrupt(
                raw,
                response_bodies=ControlResponseBodies(
                    interrupted="已中断当前回复。",
                    idle="当前没有运行中的回复。",
                ),
            )
            return

        await self._start_typing(from_user_id, context_token)
        ingress = self._ingress
        if ingress is None:
            raise RuntimeError("Weixin ingress 未绑定")
        await ingress.admit(raw)

    async def _import_image(self, item: dict[str, Any]) -> AttachmentRef | None:
        img = item.get("image_item")
        if not isinstance(img, dict) or not isinstance(img.get("media"), dict):
            return None
        aes_key_b64 = _resolve_image_aes_key(img)
        return await self._import_generic_media(
            img["media"],
            kind=AttachmentKind.IMAGE,
            filename="image.jpg",
            media_type="image/jpeg",
            aes_key_override=aes_key_b64,
        )

    async def _import_generic_media(
        self,
        media: Mapping[str, Any],
        *,
        kind: AttachmentKind,
        filename: str,
        media_type: str,
        aes_key_override: str | None = None,
    ) -> AttachmentRef | None:
        if self._http is None or self._ilink_cfg is None or self._attachment_import is None:
            return None
        eqp = str(media.get("encrypt_query_param", "") or "").strip()
        full_url = str(media.get("full_url", "") or "").strip()
        if not eqp and not full_url:
            return None
        aes_key_b64 = aes_key_override if aes_key_override is not None else str(media.get("aes_key", "") or "").strip()
        try:
            payload = await download_cdn_bytes(
                self._http,
                cdn_base_url=self._ilink_cfg.cdn_base_url,
                encrypted_query_param=eqp,
                full_url=full_url,
                aes_key_b64=aes_key_b64,
                max_bytes=_MAX_ATTACHMENT_BYTES,
            )
            return await self._attachment_import.import_bytes(
                payload,
                kind=kind,
                filename=filename,
                media_type=media_type,
            )
        except BaseException as error:
            logger.warning("微信附件下载/导入失败 (%s): %s", filename, error)
            return None

    async def _read_attachments(
        self,
        refs: tuple[AttachmentRef, ...],
    ) -> list[tuple[AttachmentRef, bytes]]:
        if len(refs) > _MAX_ATTACHMENT_COUNT:
            raise ValueError("微信附件数量超过上限")
        reader = self._attachment_read
        if refs and reader is None:
            raise RuntimeError("Weixin outbound 缺少 attachment_read")
        result: list[tuple[AttachmentRef, bytes]] = []
        for ref in refs:
            assert reader is not None
            lease = await reader.acquire(ref)
            try:
                if lease.ref != ref:
                    raise RuntimeError("Weixin attachment lease ref 不匹配")
                data = await lease.read_bytes(max_bytes=max(ref.size_bytes, 1))
                if len(data) != ref.size_bytes:
                    raise ValueError("Weixin attachment size 不匹配")
                if hashlib.sha256(data).hexdigest() != ref.sha256:
                    raise ValueError("Weixin attachment sha256 不匹配")
                result.append((ref, data))
            finally:
                await lease.aclose()
        return result

    async def _start_typing(self, user_id: str, context_token: str) -> None:
        if not self._config.enable_typing or self._ilink is None or self._ilink_cfg is None:
            return
        try:
            cfg_resp = await self._ilink.get_config(self._ilink_cfg, user_id, context_token)
            ticket = str(cfg_resp.get("typing_ticket", "") or "").strip()
            if ticket:
                self._typing_tickets[user_id] = ticket
                await self._ilink.send_typing(self._ilink_cfg, user_id, ticket, TYPING_STATUS_TYPING)
        except BaseException:
            pass

    async def _cancel_typing(self, user_id: str) -> None:
        ticket = self._typing_tickets.pop(user_id, "")
        if not ticket or not self._config.enable_typing or self._ilink is None or self._ilink_cfg is None:
            return
        try:
            await self._ilink.send_typing(self._ilink_cfg, user_id, ticket, TYPING_STATUS_CANCEL)
        except BaseException:
            pass

from __future__ import annotations

from .config import TelegramChannelConfig

import asyncio
from collections import OrderedDict, deque
from collections.abc import Awaitable, Callable, Mapping
from contextlib import suppress
from datetime import datetime, timezone
import hashlib
import logging
import re
from typing import Any, cast

from telegram import Bot, BotCommand, Message as TelegramMessage, Update
from telegram.error import BadRequest, TelegramError
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    TypeHandler,
    filters,
)
from telegramify_markdown.converter import convert_with_segments
from telegramify_markdown.entity import split_entities

from agent.plugin_composition.credentials import CredentialRef, ProviderClient
from plugins.channels.contract import (
    CHANNEL_STEER,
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
from plugins.commands.contract import COMMANDS, Commands
from plugins.ledger.contract import MessageCatalog
from plugins.reply.contract import REPLY_STATUS, ReplyStatus

from .media_group import MediaGroupCollector
from .reply_context import build_reply_inbound_text
from .stream_bridge import TelegramReplyStreamBridge
from .telegram_utils import (
    TelegramBotRateCoordinator,
    TelegramOutboundLimiter,
    TelegramStreamPacer,
    format_telegram_target,
    parse_telegram_target,
    split_utf16_chunks,
    strip_chunk,
)

logger = logging.getLogger(__name__)

_CHANNEL = "telegram"
_SEEN_LIMIT = 500
_KNOWN_CHATS_LIMIT = 1024
_CHAT_LOCKS_LIMIT = 256
_MAX_ATTACHMENT_BYTES = 50 * 1024 * 1024
_MAX_ATTACHMENT_COUNT = 16
_MAX_MESSAGE_UTF16 = 4090
_VALID_TG_CMD = re.compile(r"^[a-z0-9_]{1,32}$")


class _MessageDeduper:
    """Keep a bounded provider message window for polling redelivery."""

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


def _format_user_label(user: object | None) -> str | None:
    if user is None:
        return None
    first = str(getattr(user, "first_name", "") or "").strip()
    last = str(getattr(user, "last_name", "") or "").strip()
    username = str(getattr(user, "username", "") or "").strip()
    full_name = f"{first} {last}".strip()
    if full_name and username:
        return f"{full_name} (@{username})"
    if full_name:
        return full_name
    if username:
        return f"@{username}"
    return None


def _extract_forward_label(message: object) -> str | None:
    origin = getattr(message, "forward_origin", None)
    if origin is None:
        return None
    sender_user = getattr(origin, "sender_user", None)
    if sender_user is not None:
        return _format_user_label(sender_user)
    sender_name = str(getattr(origin, "sender_user_name", "") or "").strip()
    if sender_name:
        return sender_name
    for attr in ("sender_chat", "chat"):
        chat_obj = getattr(origin, attr, None)
        if chat_obj is not None:
            title = str(getattr(chat_obj, "title", "") or "").strip()
            username = str(getattr(chat_obj, "username", "") or "").strip()
            if title and username:
                return f"{title} (@{username})"
            if title:
                return title
            if username:
                return f"@{username}"
    return None


def _extract_structured_text(message: object) -> str:
    """将位置、场馆或联系人卡片转为清晰可读文本，避免结构化消息入站为空。"""
    venue = getattr(message, "venue", None)
    loc = getattr(venue, "location", None) if venue is not None else getattr(message, "location", None)
    if venue is not None and loc is not None:
        title = str(getattr(venue, "title", "") or "").strip()
        address = str(getattr(venue, "address", "") or "").strip()
        lat = getattr(loc, "latitude", None)
        lon = getattr(loc, "longitude", None)
        head = " · ".join(p for p in (title, address) if p)
        return f"[地点] {head} ({lat}, {lon})".strip()
    if loc is not None:
        lat = getattr(loc, "latitude", None)
        lon = getattr(loc, "longitude", None)
        return f"[位置] 纬度 {lat}, 经度 {lon}"
    contact = getattr(message, "contact", None)
    if contact is not None:
        first = str(getattr(contact, "first_name", "") or "").strip()
        last = str(getattr(contact, "last_name", "") or "").strip()
        phone = str(getattr(contact, "phone_number", "") or "").strip()
        full = f"{first} {last}".strip() or "未知姓名"
        return f"[联系人数据] {full}" + (f" · {phone}" if phone else "")
    return ""


def _extract_thread_id(message: object) -> int | None:
    is_topic = bool(getattr(message, "is_topic_message", False))
    raw_tid = getattr(message, "message_thread_id", None)
    if is_topic and isinstance(raw_tid, int) and raw_tid > 0:
        return raw_tid
    return None


def _extract_explicit_reply(message: object) -> object | None:
    """仿照 Memoh telegramExplicitReply：过滤掉 Forum Topic 默认挂在非回复消息上的话题根引用。"""
    reply = getattr(message, "reply_to_message", None)
    if reply is None:
        return None
    thread_id = _extract_thread_id(message)
    reply_mid = getattr(reply, "message_id", None)
    if thread_id is not None and isinstance(reply_mid, int) and reply_mid == thread_id:
        return None
    return reply


def _has_exact_username_mention(text: str, bot_username: str) -> bool:
    uname = bot_username.strip().lstrip("@").lower()
    if not uname:
        return False
    pattern = re.compile(rf"(?<![a-z0-9_])@{re.escape(uname)}(?![a-z0-9_])", re.IGNORECASE)
    return pattern.search(text) is not None


def _strip_leading_bot_mention(text: str, bot_username: str) -> str:
    uname = bot_username.strip().lstrip("@")
    if not uname:
        return text
    cleaned = re.sub(rf"^\s*@{re.escape(uname)}\b[\s,:：，]*", "", text, count=1, flags=re.IGNORECASE)
    return cleaned.strip() or text.strip()


def _parse_slash_command(text: str) -> tuple[str, str]:
    stripped = text.strip()
    if not stripped.startswith("/"):
        return "", ""
    token = stripped.split(maxsplit=1)[0]
    if "@" in token:
        cmd, target = token.split("@", 1)
        return cmd.lower(), target.strip().lower()
    return token.lower(), ""


def build_telegram_channel(
    context: ChannelFactoryContext,
    *,
    create_client: Callable[[Mapping[str, CredentialRef]], Awaitable[ProviderClient]],
    catalog: MessageCatalog | None = None,
) -> ChannelAdapter:
    """Build a side-effect-free Telegram adapter for the exact Core binding."""

    if not isinstance(context, ChannelFactoryContext):
        raise TypeError("Telegram channel factory 只接受 ChannelFactoryContext")
    if context.ingress is None:
        raise RuntimeError("Telegram channel 需要 Core ingress")
    if context.identity is None:
        raise RuntimeError("Telegram channel 需要 Core identity")
    if context.attachment_import is None:
        raise RuntimeError("Telegram channel 需要 Core attachment import")
    return TelegramChannelAdapter(context, create_client=create_client, catalog=catalog)


class TelegramChannelAdapter:
    """Own Telegram polling, streaming preview and delivery while Core owns admission and state."""

    name = _CHANNEL
    v3_inbound_identity = InboundIdentity.PROVIDER_MESSAGE_ID

    def __init__(
        self,
        context: ChannelFactoryContext,
        *,
        create_client: Callable[[Mapping[str, CredentialRef]], Awaitable[ProviderClient]],
        catalog: MessageCatalog | None = None,
    ) -> None:
        self._context = context
        self._binding_token = context.binding_token
        self._ingress = context.ingress
        self._identity = context.identity
        self._create_client = create_client
        self._catalog = catalog
        parsed_cfg = TelegramChannelConfig.model_validate(context.config)
        self._token_ref = parsed_cfg.token
        self._api_base = parsed_cfg.api_base.rstrip("/")
        self._stream_enabled = parsed_cfg.stream_enabled
        self._show_tool_calls = parsed_cfg.show_tool_calls
        self._group_require_mention = parsed_cfg.group_require_mention
        self._media_group_window_s = parsed_cfg.media_group_window_ms / 1000.0
        self._attachment_import = context.attachment_import
        self._attachment_read = context.attachment_read
        raw_allow_from = context.config.get("allow_from", ())
        if not isinstance(raw_allow_from, (list, tuple)):
            raise TypeError("Telegram allow_from 必须是数组")
        self._allow_from = frozenset(str(item) for item in raw_allow_from)
        raw_timeout = context.config.get("timeout_seconds", 30.0)
        if not isinstance(raw_timeout, (int, float)) or isinstance(raw_timeout, bool):
            raise TypeError("Telegram timeout_seconds 必须是数字")
        self._timeout = float(raw_timeout)
        self._runtime: ChannelRuntimePorts | None = None
        self._presentation: ChannelPresentationPorts | None = None
        self._provider_client: Any | None = None
        self._app: Application[Any, Any, Any, Any, Any, Any] | None = None
        self._bot_id: int | None = None
        self._bot_username: str = ""
        self._known_chats: OrderedDict[str, str] = OrderedDict()
        self._chat_locks: OrderedDict[int, asyncio.Lock] = OrderedDict()
        self._deduper = _MessageDeduper(_SEEN_LIMIT)
        self._rate_coordinator = TelegramBotRateCoordinator()
        self._limiter = TelegramOutboundLimiter(self._rate_coordinator)
        self._stream_pacer = TelegramStreamPacer(self._rate_coordinator)
        self._media_groups: MediaGroupCollector[tuple[Update, ContextTypes.DEFAULT_TYPE]] | None = None
        self._stream_bridge: TelegramReplyStreamBridge | None = None
        self._stream_task: asyncio.Task[None] | None = None
        self._stop_seq = 0
        self._admission_open = False
        self._started = False
        self._stopping = False
        self._stop_task: asyncio.Task[StopReceipt] | None = None

    def _remember_chat(self, key: str, chat_id_str: str) -> None:
        if not key:
            return
        self._known_chats[key] = chat_id_str
        self._known_chats.move_to_end(key)
        while len(self._known_chats) > _KNOWN_CHATS_LIMIT:
            self._known_chats.popitem(last=False)

    def _lock_for_chat(self, chat_id: int) -> asyncio.Lock:
        lock = self._chat_locks.get(chat_id)
        if lock is not None:
            self._chat_locks.move_to_end(chat_id)
            return lock
        lock = asyncio.Lock()
        self._chat_locks[chat_id] = lock
        while len(self._chat_locks) > _CHAT_LOCKS_LIMIT:
            oldest_cid, oldest_lock = next(iter(self._chat_locks.items()))
            if oldest_lock.locked():
                break
            self._chat_locks.pop(oldest_cid, None)
        return lock

    def attach_runtime(self, ports: ChannelRuntimePorts) -> None:
        if self._runtime is not None:
            raise RuntimeError("Telegram runtime 不能重复绑定")
        if ports.ingress is None or ports.identity is None:
            raise RuntimeError("Telegram runtime 缺少 ingress 或 identity")
        self._runtime = ports

    def attach_presentation(self, ports: ChannelPresentationPorts) -> None:
        if self._presentation is not None:
            raise RuntimeError("Telegram presentation 不能重复绑定")
        if ports.control is None:
            raise RuntimeError("Telegram channel 缺少 control port")
        self._presentation = ports

    def open_admission(self) -> None:
        if self._stopping or self._runtime is None:
            raise RuntimeError("Telegram channel 尚未准备好 admission")
        self._admission_open = True

    def close_admission(self) -> None:
        self._admission_open = False

    async def _borrow_reply_status(self) -> ReplyStatus | None:
        open_scope = self._context.open_scope
        if open_scope is None:
            return None
        async with open_scope() as scope:
            with scope.borrow(REPLY_STATUS) as service:
                return None if service is None else cast(ReplyStatus, service)

    async def _has_active_session_turn(self, session_id: str) -> bool:
        reader = await self._borrow_reply_status()
        if reader is None:
            return True
        return any(item.active for item in reader.snapshot(session_id))

    async def _try_steer(
        self,
        session_id: str,
        message_id: str,
        inbound: ChannelInboundMessage,
    ) -> bool:
        open_scope = self._context.open_scope
        if open_scope is None:
            return False
        with suppress(Exception):
            async with open_scope() as scope:
                with scope.borrow(CHANNEL_STEER) as service:
                    if service is None:
                        return False
                    return await service.stage(session_id, message_id, inbound)
        return False

    async def _sync_command_menu(self) -> None:
        if self._app is None:
            return
        commands: list[BotCommand] = [BotCommand("stop", "中断当前回复")]
        seen = {"stop"}
        open_scope = self._context.open_scope
        if open_scope is not None:
            with suppress(Exception):
                async with open_scope() as scope:
                    with scope.borrow(COMMANDS) as svc:
                        if svc is not None:
                            catalog = cast(Commands, svc).freeze()
                            for desc in catalog.descriptors:
                                cmd_name = desc.name.strip().lstrip("/").lower()
                                cmd_desc = desc.description.strip()[:256]
                                if (
                                    cmd_name
                                    and cmd_desc
                                    and cmd_name not in seen
                                    and _VALID_TG_CMD.fullmatch(cmd_name) is not None
                                ):
                                    seen.add(cmd_name)
                                    commands.append(BotCommand(cmd_name, cmd_desc))
                                    if len(commands) >= 100:
                                        break
        try:
            _ = await self._app.bot.set_my_commands(commands)
        except (TelegramError, OSError, TimeoutError) as exc:
            logger.warning("[telegram] 注册命令菜单失败（已忽略，不影响消息收发）: %s", exc)

    def _current_bot(self) -> Bot | None:
        return None if self._app is None else self._app.bot

    async def start(self) -> ChannelReady:
        if self._started or self._stopping:
            raise RuntimeError("Telegram channel 已启动或正在停止")
        token_ref = self._token_ref
        if token_ref is None:
            raise RuntimeError("Telegram channel 缺少 token credential")
        try:
            self._provider_client = await self._create_client({"token": token_ref})
            token = self._provider_client.credential(token_ref)
            builder = (
                Application.builder()
                .token(token)
                .base_url(f"{self._api_base}/bot")
                .base_file_url(f"{self._api_base}/file/bot")
                .connect_timeout(self._timeout)
                .read_timeout(self._timeout)
                .write_timeout(self._timeout)
                .pool_timeout(self._timeout)
            )
            self._app = builder.build()
            self._media_groups = MediaGroupCollector(
                window_s=self._media_group_window_s,
                max_items_per_group=_MAX_ATTACHMENT_COUNT,
                on_flush=self._flush_media_group,
                on_error=self._on_media_group_error,
            )
            non_edited = ~filters.UpdateType.EDITED
            self._app.add_handler(TypeHandler(Update, self._on_raw_update), group=-1)
            self._app.add_handler(CommandHandler("stop", self._on_update, filters=non_edited))
            self._app.add_handler(MessageHandler(filters.COMMAND & non_edited, self._on_update))
            supported_media = (
                filters.TEXT
                | filters.PHOTO
                | filters.Document.ALL
                | filters.VOICE
                | filters.AUDIO
                | filters.VIDEO
                | filters.VIDEO_NOTE
                | filters.ANIMATION
                | filters.Sticker.ALL
                | filters.LOCATION
                | filters.CONTACT
            )
            self._app.add_handler(
                MessageHandler(supported_media & ~filters.COMMAND & non_edited, self._on_update)
            )
            self._app.add_error_handler(self._on_update_error)
            await self._app.initialize()
            me = self._app.bot.bot
            self._bot_id = getattr(me, "id", None)
            self._bot_username = str(getattr(me, "username", "") or "").strip()
            await self._app.start()
            updater = self._app.updater
            if updater is None:
                raise RuntimeError("Telegram updater 未初始化")
            allowed_updates = list(Update.ALL_TYPES)
            if "stopped_message_generation" not in allowed_updates:
                allowed_updates.append("stopped_message_generation")
            await updater.start_polling(
                allowed_updates=allowed_updates,
                error_callback=self._on_polling_error,
            )
            await self._sync_command_menu()
            if self._stream_enabled and self._context.open_scope is not None:
                self._stream_bridge = TelegramReplyStreamBridge(
                    borrow_reply_status=self._borrow_reply_status,
                    get_bot=self._current_bot,
                    is_ready=lambda: self._started and self._admission_open and not self._stopping,
                    pacer=self._stream_pacer,
                    catalog=self._catalog,
                    show_tool_calls=self._show_tool_calls,
                )
                spawn_owned = self._context.spawn_owned
                if spawn_owned is not None:
                    self._stream_task = await spawn_owned(
                        self._stream_bridge.serve(),
                        name="telegram-reply-stream",
                    )
                else:
                    self._stream_task = asyncio.create_task(
                        self._stream_bridge.serve(),
                        name="telegram-reply-stream",
                    )
            self._started = True
            return ChannelReady(
                binding_token=self._binding_token,
                subscriptions=("telegram.polling",),
                admission_open=False,
            )
        except BaseException:
            receipt = await self.stop()
            if not receipt.resources_closed:
                logger.error("Telegram 启动后清理未完成: %s", receipt.failures)
            raise

    async def deliver(self, request: ProviderDeliveryRequest) -> ProviderDeliveryReceipt:
        if request.binding_token != self._binding_token:
            raise RuntimeError("Telegram delivery binding token 不匹配")
        if self._app is None or not self._started:
            raise RuntimeError("Telegram channel 尚未 start")
        try:
            resolved_target = self._resolve_recipient(request.recipient)
            chat_id, thread_id = parse_telegram_target(resolved_target)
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
                error=f"Telegram 发送准备失败: {error}",
            )

        provider_ids: list[str] = []
        extra_kwargs: dict[str, Any] = {}
        if thread_id is not None:
            extra_kwargs["message_thread_id"] = thread_id
        app = self._app
        assert app is not None
        try:
            if request.body.strip():
                provider_ids.extend(
                    await self._send_markdown(chat_id, request.body, thread_id=thread_id)
                )
            for ref, data in attachments:
                if ref.kind is AttachmentKind.IMAGE:
                    message = await self._limiter.run(
                        chat_id,
                        kind="send",
                        label="send_photo",
                        action=lambda data=data, ref=ref: app.bot.send_photo(
                            chat_id=chat_id,
                            photo=data,
                            filename=ref.filename or "image",
                            **extra_kwargs,
                        ),
                    )
                else:
                    message = await self._limiter.run(
                        chat_id,
                        kind="send",
                        label="send_document",
                        action=lambda data=data, ref=ref: app.bot.send_document(
                            chat_id=chat_id,
                            document=data,
                            filename=ref.filename or ref.artifact_id,
                            **extra_kwargs,
                        ),
                    )
                message_id = getattr(message, "message_id", None)
                if message_id is not None:
                    provider_ids.append(str(message_id))
        except (TelegramError, OSError, TimeoutError) as error:
            return ProviderDeliveryReceipt(
                request.delivery_id,
                DeliveryStatus.FAILED,
                tuple(provider_ids),
                error=f"Telegram provider 回执未确认: {type(error).__name__}",
            )
        return ProviderDeliveryReceipt(
            request.delivery_id,
            DeliveryStatus.DELIVERED,
            tuple(provider_ids),
        )

    async def stop(self) -> StopReceipt:
        self._stopping = True
        self._admission_open = False
        if self._stop_task is None:
            self._stop_task = asyncio.create_task(
                self._stop(), name=self.name + "-channel-stop"
            )
        return await asyncio.shield(self._stop_task)

    async def _stop(self) -> StopReceipt:
        self._stopping = True
        self._admission_open = False
        failures: list[ChannelCleanupFailure] = []
        if self._media_groups is not None:
            try:
                await self._media_groups.close(flush_pending=False)
            except BaseException as error:
                failures.append(self._cleanup_failure("media_groups", error))
            else:
                self._media_groups = None
        if self._stream_bridge is not None:
            try:
                await self._stream_bridge.stop()
            except BaseException as error:
                failures.append(self._cleanup_failure("stream_bridge", error))
            else:
                self._stream_bridge = None
        if self._stream_task is not None:
            self._stream_task.cancel()
            try:
                await self._stream_task
            except asyncio.CancelledError:
                pass
            except BaseException as error:
                failures.append(self._cleanup_failure("stream_task", error))
            self._stream_task = None

        app = self._app
        if app is not None:
            updater = app.updater
            if updater is not None and updater.running:
                try:
                    await updater.stop()
                except BaseException as error:
                    failures.append(self._cleanup_failure("updater", error))
            if app.running:
                try:
                    await app.stop()
                except BaseException as error:
                    failures.append(self._cleanup_failure("application", error))
            try:
                await app.shutdown()
            except BaseException as error:
                failures.append(self._cleanup_failure("shutdown", error))
            if not any(
                item.resource in {"updater", "application", "shutdown"}
                for item in failures
            ):
                self._app = None
        provider = self._provider_client
        if provider is not None and self._app is None:
            try:
                await provider.aclose()
            except BaseException as error:
                failures.append(self._cleanup_failure("provider", error))
            else:
                self._provider_client = None
        self._started = False
        if failures or self._app is not None or self._provider_client is not None:
            self._stop_task = None
            return StopReceipt(
                self._binding_token,
                resources_closed=False,
                failures=tuple(failures),
            )
        return StopReceipt(self._binding_token, resources_closed=True)

    def _cleanup_failure(
        self, resource: str, error: BaseException
    ) -> ChannelCleanupFailure:
        return ChannelCleanupFailure(
            stage="adapter",
            plugin_id="telegram_channel",
            generation_id=self._context.generation_id,
            binding_token=self._binding_token,
            resource=resource,
            error_type=type(error).__name__,
            message=str(error) or type(error).__name__,
            retry_action="再次调用 Telegram channel.stop()",
        )

    def _is_directed_at_bot(self, message: TelegramMessage) -> tuple[bool, bool, bool]:
        text = str(getattr(message, "text", None) or getattr(message, "caption", None) or "").strip()
        cmd, cmd_target = _parse_slash_command(text)
        bot_uname = self._bot_username.lower()
        if cmd:
            if cmd_target and bot_uname and cmd_target != bot_uname:
                return False, False, False
            return False, False, True

        mentioned = False
        entities = tuple(getattr(message, "entities", ()) or ()) + tuple(
            getattr(message, "caption_entities", ()) or ()
        )
        for ent in entities:
            ent_type = str(getattr(ent, "type", "") or "").lower()
            ent_user = getattr(ent, "user", None)
            if ent_type == "text_mention" and ent_user is not None:
                if self._bot_id is not None and getattr(ent_user, "id", None) == self._bot_id:
                    mentioned = True
                    break
                if bot_uname and str(getattr(ent_user, "username", "") or "").lower() == bot_uname:
                    mentioned = True
                    break
        if not mentioned and bot_uname and _has_exact_username_mention(text, bot_uname):
            mentioned = True

        reply = _extract_explicit_reply(message)
        reply_to_bot = False
        if reply is not None:
            reply_user = getattr(reply, "from_user", None)
            if reply_user is not None and self._bot_id is not None:
                reply_to_bot = getattr(reply_user, "id", None) == self._bot_id
        return mentioned, reply_to_bot, False

    async def _on_raw_update(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        """响应 Bot API 10.3 私聊原生草稿停止按钮（stopped_message_generation）。"""
        del context
        stopped = update.api_kwargs.get("stopped_message_generation")
        if not isinstance(stopped, Mapping):
            return
        if not self._admission_open or self._presentation is None:
            return
        chat_obj = stopped.get("chat")
        if not isinstance(chat_obj, Mapping):
            return
        raw_chat_id = chat_obj.get("id")
        # sendMessageDraft 仅在私聊有效（chat_id > 0 == user_id）
        if not isinstance(raw_chat_id, int) or raw_chat_id <= 0:
            return
        if self._allow_from and str(raw_chat_id) not in self._allow_from:
            allowed_chat_ids = {
                self._known_chats.get(item.lower().lstrip("@"), "")
                for item in self._allow_from
            }
            if str(raw_chat_id) not in allowed_chat_ids:
                return
        raw_tid = stopped.get("message_thread_id")
        thread_id = raw_tid if isinstance(raw_tid, int) and raw_tid > 0 else None
        target = format_telegram_target(raw_chat_id, thread_id)
        session_id = f"{_CHANNEL}:{target}"
        if not await self._has_active_session_turn(session_id):
            return
        self._stop_seq += 1
        synthetic_id = f"draft-stop-{update.update_id}-{self._stop_seq}"
        if self._deduper.seen(f"{raw_chat_id}:{synthetic_id}"):
            return
        control = self._presentation.control
        if control is None:
            return
        raw = RawInbound(
            message_id=synthetic_id,
            provider_identity=str(raw_chat_id),
            recipient=target,
            message=ChannelInboundMessage(
                channel=_CHANNEL,
                sender=str(raw_chat_id),
                chat_id=target,
                content="/stop",
                timestamp=datetime.now(timezone.utc),
                metadata={"stopped_draft_id": int(stopped.get("draft_id", 1) or 1)},
                attachments=(),
            ),
        )
        _ = await control.interrupt(
            raw,
            response_bodies=ControlResponseBodies(
                interrupted="已停止生成当前回复。",
                idle="当前没有正在进行的回复。",
            ),
        )

    async def _on_media_group_error(
        self,
        batch: list[tuple[Update, ContextTypes.DEFAULT_TYPE]],
        error: Exception,
    ) -> None:
        logger.error("Telegram 相册聚合处理失败", exc_info=error)
        if not batch:
            return
        first_update, _ = batch[0]
        message = first_update.effective_message
        user = first_update.effective_user
        if message is None or user is None or not self._is_allowed(user):
            return
        with suppress(TelegramError, OSError, TimeoutError):
            _ = await message.reply_text(
                "相册附件处理失败，未能确认是否已接收。请稍后检查会话或重新发送。",
                do_quote=True,
            )

    async def _on_update_error(
        self,
        update: object,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        logger.error("Telegram update 处理失败", exc_info=context.error)
        if not isinstance(update, Update):
            return
        message = update.effective_message
        user = update.effective_user
        if message is None or user is None or not self._is_allowed(user):
            return
        _ = await message.reply_text(
            "消息处理失败，未能确认是否已接收。请稍后查看会话；若消息未出现，请重新发送。",
            do_quote=True,
        )

    async def _on_update(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
    ) -> None:
        message = update.effective_message
        chat = update.effective_chat
        user = update.effective_user
        if message is None or chat is None or user is None:
            return
        if not self._is_allowed(user):
            logger.warning("[telegram] 拒绝未授权用户 id=%s", user.id)
            return

        raw_text_probe = str(getattr(message, "text", None) or getattr(message, "caption", None) or "").strip()
        cmd_name, cmd_target = _parse_slash_command(raw_text_probe)
        if cmd_name and cmd_target and self._bot_username and cmd_target != self._bot_username.lower():
            return

        if not self._admission_open:
            _ = await message.reply_text(
                "服务正在启动或停止，这条消息尚未接收。请稍后重新发送。",
                do_quote=True,
            )
            return
        message_id = str(getattr(message, "message_id", "") or "").strip()
        if not message_id or self._deduper.seen(f"{chat.id}:{message_id}"):
            return

        media_group_id = str(getattr(message, "media_group_id", "") or "").strip()
        if (
            media_group_id
            and self._media_groups is not None
            and self._media_groups.push(chat.id, media_group_id, (update, context))
        ):
            return

        if self._media_groups is not None:
            await self._media_groups.submit_single_in_order(chat.id, (update, context))
        else:
            async with self._lock_for_chat(chat.id):
                await self._admit_message_batch([(update, context)])

    async def _flush_media_group(
        self,
        batch: list[tuple[Update, ContextTypes.DEFAULT_TYPE]],
    ) -> None:
        if not batch or not self._admission_open:
            return
        await self._admit_message_batch(batch)

    async def _extract_message_media(
        self,
        message: object,
        context: ContextTypes.DEFAULT_TYPE,
        *,
        remaining_slots: int = _MAX_ATTACHMENT_COUNT,
        filename_prefix: str = "",
    ) -> tuple[list[AttachmentRef], str]:
        attachments: list[AttachmentRef] = []
        fallback_label = ""
        mid = getattr(message, "message_id", "0")
        pfx = f"{filename_prefix}-" if filename_prefix else ""

        def has_room() -> bool:
            return len(attachments) < remaining_slots

        photos = getattr(message, "photo", None)
        if photos and has_room():
            photo = photos[-1]
            attachments.append(
                await self._download_attachment(
                    context,
                    str(photo.file_id),
                    kind=AttachmentKind.IMAGE,
                    filename=f"{pfx}image-{mid}.jpg",
                    media_type="image/jpeg",
                )
            )
            fallback_label = "[图片]"
        document = getattr(message, "document", None)
        if document is not None and has_room():
            attachments.append(
                await self._download_attachment(
                    context,
                    str(document.file_id),
                    kind=AttachmentKind.FILE,
                    filename=document.file_name or f"{pfx}attachment",
                    media_type=document.mime_type or "application/octet-stream",
                )
            )
            fallback_label = fallback_label or f"[文件: {document.file_name or 'attachment'}]"
        voice = getattr(message, "voice", None)
        if voice is not None and has_room():
            attachments.append(
                await self._download_attachment(
                    context,
                    str(voice.file_id),
                    kind=AttachmentKind.FILE,
                    filename=f"{pfx}voice-{mid}.ogg",
                    media_type=getattr(voice, "mime_type", None) or "audio/ogg",
                )
            )
            fallback_label = fallback_label or "[语音消息]"
        audio = getattr(message, "audio", None)
        if audio is not None and has_room():
            attachments.append(
                await self._download_attachment(
                    context,
                    str(audio.file_id),
                    kind=AttachmentKind.FILE,
                    filename=getattr(audio, "file_name", None) or f"{pfx}audio-{mid}.mp3",
                    media_type=getattr(audio, "mime_type", None) or "audio/mpeg",
                )
            )
            fallback_label = fallback_label or "[音频]"
        video = getattr(message, "video", None)
        if video is not None and has_room():
            attachments.append(
                await self._download_attachment(
                    context,
                    str(video.file_id),
                    kind=AttachmentKind.FILE,
                    filename=getattr(video, "file_name", None) or f"{pfx}video-{mid}.mp4",
                    media_type=getattr(video, "mime_type", None) or "video/mp4",
                )
            )
            fallback_label = fallback_label or "[视频]"
        video_note = getattr(message, "video_note", None)
        if video_note is not None and has_room():
            attachments.append(
                await self._download_attachment(
                    context,
                    str(video_note.file_id),
                    kind=AttachmentKind.FILE,
                    filename=f"{pfx}video-note-{mid}.mp4",
                    media_type="video/mp4",
                )
            )
            fallback_label = fallback_label or "[圆形视频消息]"
        animation = getattr(message, "animation", None)
        if animation is not None and has_room():
            attachments.append(
                await self._download_attachment(
                    context,
                    str(animation.file_id),
                    kind=AttachmentKind.FILE,
                    filename=getattr(animation, "file_name", None) or f"{pfx}animation-{mid}.mp4",
                    media_type=getattr(animation, "mime_type", None) or "video/mp4",
                )
            )
            fallback_label = fallback_label or "[动图]"
        sticker = getattr(message, "sticker", None)
        if sticker is not None and has_room():
            is_animated = bool(getattr(sticker, "is_animated", False))
            is_video = bool(getattr(sticker, "is_video", False))
            emoji = str(getattr(sticker, "emoji", "") or "").strip()
            thumb = getattr(sticker, "thumbnail", None)
            if not is_animated and not is_video:
                attachments.append(
                    await self._download_attachment(
                        context,
                        str(sticker.file_id),
                        kind=AttachmentKind.IMAGE,
                        filename=f"{pfx}sticker-{mid}.webp",
                        media_type="image/webp",
                    )
                )
            elif thumb is not None and getattr(thumb, "file_id", None):
                attachments.append(
                    await self._download_attachment(
                        context,
                        str(thumb.file_id),
                        kind=AttachmentKind.IMAGE,
                        filename=f"{pfx}sticker-preview-{mid}.webp",
                        media_type="image/webp",
                    )
                )
            fallback_label = fallback_label or (f"[贴纸 {emoji}]".strip() if emoji else "[贴纸]")
        return attachments, fallback_label

    async def _admit_message_batch(
        self,
        batch: list[tuple[Update, ContextTypes.DEFAULT_TYPE]],
    ) -> None:
        if len(batch) > 1:
            batch = sorted(
                batch,
                key=lambda pair: int(getattr(pair[0].effective_message, "message_id", 0) or 0),
            )
        first_update, first_ctx = batch[0]
        first_msg = first_update.effective_message
        chat = first_update.effective_chat
        user = first_update.effective_user
        if first_msg is None or chat is None or user is None:
            return

        is_group = chat.id < 0
        any_mentioned = False
        any_reply_bot = False
        any_cmd = False
        for upd, _ in batch:
            m = upd.effective_message
            if m is not None:
                m_ment, m_rep, m_cmd = self._is_directed_at_bot(m)
                any_mentioned = any_mentioned or m_ment
                any_reply_bot = any_reply_bot or m_rep
                any_cmd = any_cmd or m_cmd
        if is_group and self._group_require_mention and not (any_mentioned or any_reply_bot or any_cmd):
            return

        message_id = str(getattr(first_msg, "message_id", "") or "").strip()
        attachments: list[AttachmentRef] = []
        texts: list[str] = []
        fallback_labels: list[str] = []

        for upd, ctx in batch:
            msg = upd.effective_message
            if msg is None:
                continue
            raw_text = str(getattr(msg, "text", None) or getattr(msg, "caption", None) or "").strip()
            if not raw_text:
                raw_text = _extract_structured_text(msg)
            if raw_text:
                if is_group and self._bot_username and not raw_text.startswith("/"):
                    raw_text = _strip_leading_bot_mention(raw_text, self._bot_username)
                texts.append(raw_text)
            slots = _MAX_ATTACHMENT_COUNT - len(attachments)
            if slots > 0:
                msg_atts, fb_label = await self._extract_message_media(
                    msg, ctx, remaining_slots=slots
                )
                attachments.extend(msg_atts)
            else:
                fb_label = ""
            if fb_label:
                fallback_labels.append(fb_label)

        content = "\n".join(texts).strip()
        if not content and fallback_labels:
            if len(batch) > 1:
                content = f"[相册共 {len(attachments)} 项附件]"
            else:
                content = fallback_labels[0]

        metadata: dict[str, object] = {
            "username": user.username or "",
            "chat_type": str(getattr(chat, "type", "") or ""),
        }
        if is_group:
            metadata["is_mentioned"] = any_mentioned
            metadata["is_reply_to_bot"] = any_reply_bot
        if len(batch) > 1:
            metadata["media_group_id"] = str(getattr(first_msg, "media_group_id", "") or "")
            metadata["album_count"] = len(batch)

        forward_label = _extract_forward_label(first_msg)
        if forward_label:
            metadata["forward_from"] = forward_label
            content = f"【转发自 {forward_label}】\n{content}".strip()

        reply = _extract_explicit_reply(first_msg)
        if reply is not None:
            slots = _MAX_ATTACHMENT_COUNT - len(attachments)
            reply_fb = ""
            if slots > 0:
                reply_atts, reply_fb = await self._extract_message_media(
                    reply,
                    first_ctx,
                    remaining_slots=slots,
                    filename_prefix="reply",
                )
                attachments.extend(reply_atts)
            reply_text = str(
                getattr(reply, "text", None) or getattr(reply, "caption", None) or ""
            ).strip()
            if not reply_text:
                reply_text = _extract_structured_text(reply) or reply_fb
            if reply_text:
                reply_sender = _format_user_label(getattr(reply, "from_user", None))
                content = build_reply_inbound_text(
                    content,
                    reply_text,
                    sender_label=reply_sender,
                )
                metadata["reply_to_message_id"] = str(getattr(reply, "message_id", ""))

        if not content and not attachments:
            return

        sender = str(user.id)
        thread_id = _extract_thread_id(first_msg)
        target_chat_id = format_telegram_target(chat.id, thread_id)
        if thread_id is not None:
            metadata["message_thread_id"] = thread_id

        self._remember_chat(sender, str(chat.id))
        if user.username:
            self._remember_chat(str(user.username).lower(), str(chat.id))

        timestamp = getattr(first_msg, "date", None)
        if not isinstance(timestamp, datetime):
            timestamp = datetime.now(timezone.utc)
        elif timestamp.tzinfo is None or timestamp.utcoffset() is None:
            timestamp = timestamp.replace(tzinfo=timezone.utc)

        cmd_token, _ = _parse_slash_command(content)
        if cmd_token:
            rest = content.strip().split(maxsplit=1)
            tail_arg = f" {rest[1]}" if len(rest) > 1 else ""
            content = f"{cmd_token}{tail_arg}"

        inbound_msg = ChannelInboundMessage(
            channel=_CHANNEL,
            sender=sender,
            chat_id=target_chat_id,
            content="".join(
                "\u2028" if ord(char) in {10, 13} else " " if ord(char) < 32 else char
                for char in content
            ),
            timestamp=timestamp,
            metadata=cast(dict[str, Any], metadata),
            attachments=tuple(attachments),
        )
        raw = RawInbound(
            message_id=message_id,
            provider_identity=sender,
            recipient=target_chat_id,
            message=inbound_msg,
        )
        if cmd_token == "/stop" and self._presentation is not None:
            control = self._presentation.control
            if control is None:
                raise RuntimeError("Telegram control port 未绑定")
            _ = await control.interrupt(
                raw,
                response_bodies=ControlResponseBodies(
                    interrupted="已中断当前回复。",
                    idle="当前没有正在进行的回复。",
                ),
            )
            return

        if not cmd_token and not attachments:
            session_id = f"{_CHANNEL}:{target_chat_id}"
            if await self._try_steer(session_id, message_id, inbound_msg):
                return

        runtime = self._runtime
        if runtime is None or runtime.ingress is None:
            raise RuntimeError("Telegram runtime ingress 未绑定")
        _ = await runtime.ingress.admit(raw)

    async def _download_attachment(
        self,
        context: ContextTypes.DEFAULT_TYPE,
        file_id: str,
        *,
        kind: AttachmentKind,
        filename: str,
        media_type: str,
    ) -> AttachmentRef:
        runtime = self._runtime
        importer = (
            runtime.attachment_import
            if runtime is not None
            else self._attachment_import
        )
        if importer is None:
            raise RuntimeError("Telegram attachment import 未绑定")
        provider_file = await context.bot.get_file(file_id)
        downloader = getattr(provider_file, "download_as_bytearray", None)
        if not callable(downloader):
            raise RuntimeError("Telegram provider 缺少 download_as_bytearray")
        payload = bytes(await cast(Awaitable[bytes | bytearray], downloader()))
        if len(payload) > _MAX_ATTACHMENT_BYTES:
            raise ValueError("Telegram 附件超过大小上限")
        return await importer.import_bytes(
            payload,
            kind=kind,
            filename=filename,
            media_type=media_type,
        )

    def _is_allowed(self, user: object) -> bool:
        if not self._allow_from:
            return True
        user_id = str(getattr(user, "id", ""))
        username = str(getattr(user, "username", "") or "").lower()
        return user_id in self._allow_from or username in {
            item.lower().lstrip("@") for item in self._allow_from
        }

    def _resolve_recipient(self, value: str) -> str:
        raw = value.strip()
        topic_suffix = ""
        if "/" in raw:
            base, topic = raw.split("/", 1)
            raw = base.strip()
            if topic.strip():
                topic_suffix = "/" + topic.strip()
        recipient = raw.lstrip("@")
        if recipient.lstrip("-").isdigit():
            return recipient + topic_suffix
        mapped = self._known_chats.get(recipient.lower())
        if mapped is None and self._identity is not None:
            mapped = self._identity.resolve(recipient)
        if mapped is None or not mapped.lstrip("-").isdigit():
            raise ValueError(f"找不到 Telegram chat_id: {value!r}")
        return mapped + topic_suffix

    async def _read_attachments(
        self,
        refs: tuple[AttachmentRef, ...],
    ) -> list[tuple[AttachmentRef, bytes]]:
        if len(refs) > _MAX_ATTACHMENT_COUNT:
            raise ValueError("Telegram 附件数量超过上限")
        reader = self._attachment_read
        if refs and reader is None:
            raise RuntimeError("Telegram outbound 缺少 attachment_read")
        result: list[tuple[AttachmentRef, bytes]] = []
        for ref in refs:
            assert reader is not None
            lease = await reader.acquire(ref)
            try:
                if lease.ref != ref:
                    raise RuntimeError("Telegram attachment lease ref 不匹配")
                data = await lease.read_bytes(max_bytes=max(ref.size_bytes, 1))
                if len(data) != ref.size_bytes:
                    raise ValueError("Telegram attachment size 不匹配")
                if hashlib.sha256(data).hexdigest() != ref.sha256:
                    raise ValueError("Telegram attachment sha256 不匹配")
                result.append((ref, data))
            finally:
                await lease.aclose()
        return result

    async def _send_markdown(
        self,
        chat_id: int,
        text: str,
        *,
        thread_id: int | None = None,
    ) -> list[str]:
        app = self._app
        assert app is not None
        extra_kwargs: dict[str, Any] = {}
        if thread_id is not None:
            extra_kwargs["message_thread_id"] = thread_id

        try:
            rendered, entities, _ = convert_with_segments(text)
            chunks = [
                strip_chunk(chunk, chunk_entities)
                for chunk, chunk_entities in split_entities(rendered, entities, _MAX_MESSAGE_UTF16)
            ]
        except Exception:
            chunks = [(piece, []) for piece in split_utf16_chunks(text, _MAX_MESSAGE_UTF16)]

        provider_ids: list[str] = []
        for chunk, chunk_entities in chunks:
            if not chunk:
                continue
            ent_dicts = [entity.to_dict() for entity in chunk_entities] or None
            try:
                message = await self._limiter.run(
                    chat_id,
                    kind="send",
                    label="send_message",
                    action=lambda chunk=chunk, ent_dicts=ent_dicts: app.bot.send_message(
                        chat_id=chat_id,
                        text=chunk,
                        entities=ent_dicts,
                        **extra_kwargs,
                    ),
                )
            except BadRequest as exc:
                if ent_dicts is None or "entities" not in str(exc).lower():
                    raise
                message = await self._limiter.run(
                    chat_id,
                    kind="send",
                    label="send_message_plain_fallback",
                    action=lambda chunk=chunk: app.bot.send_message(
                        chat_id=chat_id,
                        text=chunk,
                        **extra_kwargs,
                    ),
                )
            message_id = getattr(message, "message_id", None)
            if message_id is not None:
                provider_ids.append(str(message_id))
        return provider_ids

    def _on_polling_error(self, error: TelegramError) -> None:
        logger.warning("[telegram] polling 异常，provider 将继续重试: %s", type(error).__name__)


__all__ = ["TelegramChannelAdapter", "build_telegram_channel"]

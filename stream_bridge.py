"""基于 REPLY_STATUS 快照流与 MESSAGE_CATALOG 工具轨迹的 Telegram 双模流式预览驱动器。"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import aclosing, suppress
import logging
from typing import Any

from telegram import Bot
from telegram.error import RetryAfter, TelegramError
from plugins.ledger.contract import MessageCatalog
from plugins.reply.contract import ReplyActivity, ReplyStatus

from .telegram_utils import (
    STREAM_PENDING_SUFFIX,
    STREAM_TOOL_HINT_SUFFIX,
    TelegramStreamPacer,
    extract_retry_after,
    format_stream_preview,
    get_shared_chat_gate,
    is_edit_unrecoverable,
    is_message_not_modified,
    normalize_stream_text,
    parse_telegram_target,
)
from .tool_trace import (
    current_catalog_head,
    format_tool_trace_block,
    has_terminal_event_since,
    read_current_turn_trace,
)

logger = logging.getLogger(__name__)

_CHANNEL_PREFIX = "telegram:"


def _pick_active_activity(items: tuple[ReplyActivity, ...]) -> ReplyActivity | None:
    active_items = [item for item in items if item.active]
    if not active_items:
        return None
    for item in reversed(active_items):
        if item.source == "conversation":
            return item
    return active_items[-1]


def compose_live_stream_body(
    *,
    live_text: str,
    catalog: MessageCatalog | None,
    session_id: str,
    show_tool_calls: bool,
    fallback_preamble: str = "",
) -> tuple[str, bool]:
    """合成当前时刻在草稿/群聊预览中展示的完整实时视图，并返回 (body_text, turn_settled)。"""
    answering = bool(live_text.strip())
    if catalog is None:
        if answering:
            return live_text.strip(), False
        if fallback_preamble.strip():
            return fallback_preamble.strip() + STREAM_TOOL_HINT_SUFFIX, False
        return "", False

    trace = read_current_turn_trace(catalog, session_id)
    if trace.turn_settled:
        return "", True

    if not show_tool_calls:
        if answering:
            return live_text.strip(), False
        if trace.preamble_texts:
            return f"{trace.preamble_texts[-1]}\n\n[正在调用工具…]", False
        return "", False

    sections: list[str] = []
    if answering:
        tool_block = format_tool_trace_block(trace, answering=True)
        if tool_block:
            sections.append(tool_block)
        sections.append(live_text.strip())
    else:
        if trace.preamble_texts:
            sections.append(trace.preamble_texts[-1])
        tool_block = format_tool_trace_block(trace, answering=False)
        if tool_block:
            sections.append(tool_block)
        elif sections:
            sections.append("[正在调用工具…]")

    return "\n\n".join(part for part in sections if part), False


class _SessionStreamRunner:
    """管理单个 Telegram 会话在一次活跃回复期间的 typing 续期、工具轨迹刷新与草稿/编辑预览。"""

    def __init__(
        self,
        *,
        session_id: str,
        chat_id: int,
        thread_id: int | None,
        bot: Bot,
        reply_status: ReplyStatus,
        catalog: MessageCatalog | None,
        pacer: TelegramStreamPacer,
        show_tool_calls: bool = True,
    ) -> None:
        self._session_id = session_id
        self._chat_id = chat_id
        self._thread_id = thread_id
        self._bot = bot
        self._reply_status = reply_status
        self._catalog = catalog
        self._pacer = pacer
        self._show_tool_calls = show_tool_calls
        self._is_private = chat_id > 0
        self._draft_id = 1
        self._has_live_draft = False
        self._last_sent_norm = ""
        self._last_group_body = ""
        self._group_msg_id: int | None = None
        self._start_seq = current_catalog_head(catalog, session_id)
        self._wake = asyncio.Event()
        self._done = asyncio.Event()

    def _can_still_emit(self) -> bool:
        """发送前最后一道同步栅栏：必须未停止、无正在投递的正式终态消息、ReplyStatus 仍活跃，且账本未落终态。"""
        if self._done.is_set():
            return False
        shared = get_shared_chat_gate(self._chat_id)
        if int(shared.get("sending_final", 0)) > 0:
            return False
        if _pick_active_activity(self._reply_status.snapshot(self._session_id)) is None:
            return False
        if has_terminal_event_since(self._catalog, self._session_id, self._start_seq):
            return False
        return True

    async def run(self) -> None:
        typing_task = asyncio.create_task(
            self._typing_loop(),
            name=f"telegram-typing:{self._session_id}",
        )
        follow_task = asyncio.create_task(
            self._status_watcher(),
            name=f"telegram-status-watch:{self._session_id}",
        )
        try:
            await self._render_loop()
        finally:
            self._done.set()
            self._wake.set()
            for task in (typing_task, follow_task):
                task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                _ = await asyncio.gather(typing_task, follow_task, return_exceptions=True)
            if not self._is_private and self._group_msg_id is not None:
                await self._cleanup_group_preview()

    async def _cleanup_group_preview(self) -> None:
        msg_id = self._group_msg_id
        self._group_msg_id = None
        if msg_id is None:
            return
        for attempt in range(2):
            try:
                _ = await self._bot.delete_message(
                    chat_id=self._chat_id,
                    message_id=msg_id,
                )
                return
            except (TelegramError, OSError, TimeoutError) as exc:
                if is_edit_unrecoverable(exc):
                    return
                if attempt == 0:
                    await asyncio.sleep(0.25)
        # 若机器人无删除权限导致 deleteMessage 失败，降级抹除省略号尾巴避免永久残留“……”占位。
        fallback_text = self._last_group_body.strip() or "[预览已结束]"
        with suppress(TelegramError, OSError, TimeoutError):
            _ = await self._bot.edit_message_text(
                chat_id=self._chat_id,
                message_id=msg_id,
                text=format_stream_preview(fallback_text, max_chars=4000),
            )

    async def _status_watcher(self) -> None:
        try:
            async with aclosing(self._reply_status.follow(self._session_id)) as frames:
                async for _ in frames:
                    self._wake.set()
                    if self._done.is_set():
                        return
                    if _pick_active_activity(self._reply_status.snapshot(self._session_id)) is None:
                        return
        finally:
            self._done.set()
            self._wake.set()

    async def _typing_loop(self) -> None:
        while self._can_still_emit():
            need_typing = (not self._is_private) or (not self._has_live_draft)
            if need_typing and self._pacer.try_acquire(self._chat_id, "typing"):
                try:
                    kwargs: dict[str, Any] = {
                        "chat_id": self._chat_id,
                        "action": "typing",
                    }
                    if self._thread_id is not None:
                        kwargs["message_thread_id"] = self._thread_id
                    _ = await self._bot.send_chat_action(**kwargs)
                except RetryAfter as exc:
                    delay = self._pacer.on_rate_limit(
                        self._chat_id,
                        "typing",
                        extract_retry_after(exc),
                    )
                    logger.debug(
                        "[telegram] typing 命中 429，静默冷却 chat_id=%s delay=%.1fs",
                        self._chat_id,
                        delay,
                    )
                except (TelegramError, OSError, TimeoutError):
                    return
            wait_s = min(
                max(0.25, self._pacer.next_delay(self._chat_id, "typing")),
                1.0,
            )
            with suppress(TimeoutError):
                _ = await asyncio.wait_for(self._done.wait(), timeout=wait_s)

    async def _render_loop(self) -> None:
        mode_kind = "draft" if self._is_private else "group_edit"
        while not self._done.is_set():
            self._wake.clear()
            current = _pick_active_activity(
                self._reply_status.snapshot(self._session_id)
            )
            if current is None or has_terminal_event_since(
                self._catalog, self._session_id, self._start_seq
            ):
                return

            preview = current.preview
            raw_text = "" if preview is None else preview.text
            if raw_text.strip():
                self._last_group_body = raw_text
            composed, settled = compose_live_stream_body(
                live_text=raw_text,
                catalog=self._catalog,
                session_id=self._session_id,
                show_tool_calls=self._show_tool_calls,
                fallback_preamble=self._last_group_body if (self._catalog is None and not raw_text.strip()) else "",
            )
            if settled:
                return

            if composed.strip():
                self._has_live_draft = bool(raw_text.strip())
                delay = self._pacer.next_delay(self._chat_id, mode_kind)
                if delay > 0:
                    with suppress(TimeoutError):
                        _ = await asyncio.wait_for(self._done.wait(), timeout=delay)
                    if not self._can_still_emit():
                        return
                    current = _pick_active_activity(
                        self._reply_status.snapshot(self._session_id)
                    )
                    if current is None:
                        return
                    preview = current.preview
                    raw_text = "" if preview is None else preview.text
                    if raw_text.strip():
                        self._last_group_body = raw_text
                    composed, settled = compose_live_stream_body(
                        live_text=raw_text,
                        catalog=self._catalog,
                        session_id=self._session_id,
                        show_tool_calls=self._show_tool_calls,
                        fallback_preamble=self._last_group_body if (self._catalog is None and not raw_text.strip()) else "",
                    )
                    if settled:
                        return
                if composed.strip() and self._can_still_emit():
                    if self._is_private:
                        await self._emit_private_draft(composed)
                    else:
                        await self._emit_group_preview(composed)
            else:
                self._has_live_draft = False

            poll_interval = 0.35 if not raw_text.strip() else 0.8
            with suppress(TimeoutError):
                _ = await asyncio.wait_for(self._wake.wait(), timeout=poll_interval)

    async def _emit_private_draft(self, body_text: str) -> None:
        rendered = format_stream_preview(body_text, max_chars=4000)
        if not rendered:
            return
        norm = normalize_stream_text(rendered)
        if norm == self._last_sent_norm:
            return
        shared = get_shared_chat_gate(self._chat_id)
        lock = shared["lock"]
        assert isinstance(lock, asyncio.Lock)
        if lock.locked() or int(shared.get("sending_final", 0)) > 0:
            return
        async with lock:
            now = asyncio.get_running_loop().time()
            if now < float(shared.get("cooldown_until", 0.0)):
                return
            if not self._can_still_emit():
                return
            if not self._pacer.try_acquire(self._chat_id, "draft"):
                return
            try:
                kwargs: dict[str, Any] = {
                    "chat_id": self._chat_id,
                    "draft_id": self._draft_id,
                    "text": rendered,
                    "api_kwargs": {"can_stop": True},
                }
                if self._thread_id is not None:
                    kwargs["message_thread_id"] = self._thread_id
                _ = await self._bot.send_message_draft(**kwargs)
                self._last_sent_norm = norm
            except RetryAfter as exc:
                delay = self._pacer.on_rate_limit(
                    self._chat_id,
                    "draft",
                    extract_retry_after(exc, default_s=self._pacer.draft_interval_s),
                )
                shared["cooldown_until"] = max(float(shared.get("cooldown_until", 0.0)), asyncio.get_running_loop().time() + delay)
                logger.debug(
                    "[telegram] sendMessageDraft 命中 429，虚拟时间戳后移 chat_id=%s delay=%.1fs",
                    self._chat_id,
                    delay,
                )
            except (TelegramError, OSError, TimeoutError) as exc:
                logger.debug("[telegram] sendMessageDraft 跳过瞬态错误: %s", exc)

    async def _emit_group_preview(self, body_text: str) -> None:
        rendered = format_stream_preview(
            body_text,
            max_chars=4000,
            suffix=STREAM_PENDING_SUFFIX,
        )
        if not rendered:
            return
        norm = normalize_stream_text(rendered)
        if norm == self._last_sent_norm:
            return
        shared = get_shared_chat_gate(self._chat_id)
        lock = shared["lock"]
        assert isinstance(lock, asyncio.Lock)
        if lock.locked() or int(shared.get("sending_final", 0)) > 0:
            return
        async with lock:
            now = asyncio.get_running_loop().time()
            if now < float(shared.get("cooldown_until", 0.0)):
                return
            if not self._can_still_emit():
                return
            if not self._pacer.try_acquire(self._chat_id, "group_edit"):
                return
            await self._do_group_preview_io(body_text, rendered, norm)

    async def _do_group_preview_io(
        self,
        body_text: str,
        rendered: str,
        norm: str,
    ) -> None:
        try:
            if self._group_msg_id is None:
                send_kwargs: dict[str, Any] = {
                    "chat_id": self._chat_id,
                    "text": rendered,
                }
                if self._thread_id is not None:
                    send_kwargs["message_thread_id"] = self._thread_id
                sent = await self._bot.send_message(**send_kwargs)
                self._group_msg_id = int(sent.message_id)
                self._last_group_body = body_text
                self._last_sent_norm = norm
                return
            _ = await self._bot.edit_message_text(
                chat_id=self._chat_id,
                message_id=self._group_msg_id,
                text=rendered,
            )
            self._last_group_body = body_text
            self._last_sent_norm = norm
        except RetryAfter as exc:
            delay = self._pacer.on_rate_limit(
                self._chat_id,
                "group_edit",
                extract_retry_after(exc, default_s=self._pacer.group_edit_interval_s),
            )
            logger.debug(
                "[telegram] 群聊预览编辑命中 429，虚拟时间戳后移 chat_id=%s delay=%.1fs",
                self._chat_id,
                delay,
            )
        except Exception as exc:
            if is_message_not_modified(exc):
                self._last_sent_norm = norm
                return
            if is_edit_unrecoverable(exc):
                self._group_msg_id = None
                return
            logger.debug("[telegram] 群聊预览更新跳过错误: %s", exc)


class TelegramReplyStreamBridge:
    """监听全局活跃回复集合，按需为 Telegram 会话启停流式预览任务。"""

    def __init__(
        self,
        *,
        borrow_reply_status: Callable[[], Awaitable[ReplyStatus | None]],
        get_bot: Callable[[], Bot | None],
        is_ready: Callable[[], bool],
        pacer: TelegramStreamPacer,
        catalog: MessageCatalog | None = None,
        show_tool_calls: bool = True,
    ) -> None:
        self._borrow_reply_status = borrow_reply_status
        self._get_bot = get_bot
        self._is_ready = is_ready
        self._pacer = pacer
        self._catalog = catalog
        self._show_tool_calls = show_tool_calls
        self._runners: dict[str, asyncio.Task[None]] = {}
        self._stopped = False

    async def serve(self) -> None:
        try:
            while not self._stopped:
                try:
                    reader = await self._borrow_reply_status()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    await asyncio.sleep(0.5)
                    continue
                if reader is None:
                    await asyncio.sleep(1.0)
                    continue
                try:
                    async with aclosing(reader.follow_active_sessions()) as frames:
                        async for active_sessions in frames:
                            if self._stopped:
                                return
                            await self._reconcile(reader, active_sessions)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.debug("[telegram] reply_status 订阅重连中", exc_info=True)
                await self._drain_runners()
                if not self._stopped:
                    await asyncio.sleep(0.2)
        finally:
            await self._drain_runners()

    async def stop(self) -> None:
        self._stopped = True
        await self._drain_runners()

    async def _reconcile(
        self,
        reader: ReplyStatus,
        active_sessions: frozenset[str],
    ) -> None:
        wanted: set[str] = set()
        if self._is_ready() and self._get_bot() is not None:
            for sid in active_sessions:
                if sid.startswith(_CHANNEL_PREFIX):
                    wanted.add(sid)

        finished_tasks: list[asyncio.Task[None]] = []
        for sid in list(self._runners):
            if sid not in wanted:
                task = self._runners.pop(sid, None)
                if task is not None:
                    task.cancel()
                    finished_tasks.append(task)
        if finished_tasks:
            with suppress(Exception):
                _ = await asyncio.gather(*finished_tasks, return_exceptions=True)

        bot = self._get_bot()
        if bot is None:
            return
        for sid in sorted(wanted):
            existing = self._runners.get(sid)
            if existing is not None and not existing.done():
                continue
            target_raw = sid[len(_CHANNEL_PREFIX) :]
            try:
                chat_id, thread_id = parse_telegram_target(target_raw)
            except ValueError:
                continue
            runner = _SessionStreamRunner(
                session_id=sid,
                chat_id=chat_id,
                thread_id=thread_id,
                bot=bot,
                reply_status=reader,
                catalog=self._catalog,
                pacer=self._pacer,
                show_tool_calls=self._show_tool_calls,
            )
            task = asyncio.create_task(
                runner.run(),
                name=f"telegram-stream-runner:{sid}",
            )
            self._runners[sid] = task
            task.add_done_callback(
                lambda done, key=sid: self._on_runner_done(key, done)
            )

    def _on_runner_done(self, sid: str, done: asyncio.Task[None]) -> None:
        if self._runners.get(sid) is done:
            self._runners.pop(sid, None)

    async def _drain_runners(self) -> None:
        tasks = list(self._runners.values())
        self._runners.clear()
        for task in tasks:
            task.cancel()
        if tasks:
            _ = await asyncio.gather(*tasks, return_exceptions=True)

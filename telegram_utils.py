"""Telegram 出站限流、双模流式节流、目标话题解析与分段实体处理。"""

from __future__ import annotations

import asyncio
from typing import Any
import logging
import weakref
from collections.abc import Awaitable, Callable
from typing import TypeVar

from telegram.error import BadRequest, NetworkError, RetryAfter, TelegramError, TimedOut
from telegramify_markdown.entity import MessageEntity

logger = logging.getLogger(__name__)
_THROTTLE_PRUNE_THRESHOLD = 256
_T = TypeVar("_T")

STREAM_PENDING_SUFFIX = "\n……"
STREAM_TOOL_HINT_SUFFIX = "\n\n[正在调用工具…]"
_SENTENCE_BREAKS = ".。!！?？…⋯;；\n"


def parse_telegram_target(value: str) -> tuple[int, int | None]:
    """解析 'chat_id' 或 'chat_id/thread_id' 格式的目标地址。"""
    raw = value.strip()
    thread_id: int | None = None
    if "/" in raw:
        chat_part, topic_part = raw.split("/", 1)
        chat_part = chat_part.strip()
        topic_part = topic_part.strip()
        if topic_part:
            parsed_topic = int(topic_part)
            if parsed_topic <= 0:
                raise ValueError(f"Telegram message_thread_id 必须为正整数: {value!r}")
            thread_id = parsed_topic
    else:
        chat_part = raw
    chat_id = int(chat_part)
    if chat_id == 0:
        raise ValueError("Telegram chat_id 不能为 0")
    return chat_id, thread_id


def format_telegram_target(chat_id: int, thread_id: int | None = None) -> str:
    """将 chat_id 与可选话题 ID 编码为稳定路由目标。"""
    if thread_id is not None and thread_id > 0:
        return f"{chat_id}/{thread_id}"
    return str(chat_id)


def sanitize_telegram_text(text: str) -> str:
    """确保流式切片边界不会产生孤立代理项或非法 UTF-8 序列。"""
    return text.encode("utf-8", "ignore").decode("utf-8")


def normalize_stream_text(value: str) -> str:
    """剥离流式占位后缀与空白，避免内容实质未变时重复调用 API。"""
    cleaned = sanitize_telegram_text(value).strip()
    if cleaned.endswith(STREAM_PENDING_SUFFIX):
        cleaned = cleaned[: -len(STREAM_PENDING_SUFFIX)].strip()
    return cleaned


def format_stream_preview(
    text: str,
    *,
    max_chars: int = 4000,
    suffix: str = "",
) -> str:
    """为流式草稿或群聊占位裁剪安全窗口，优先在自然断句或换行处滑窗。"""
    clean = sanitize_telegram_text(text).strip()
    if not clean:
        return ""
    suffix_units = utf16_units(suffix)
    budget = max(64, max_chars - suffix_units)
    if utf16_units(clean) <= budget:
        return clean + suffix
    prefix = "…\n"
    tail_budget = budget - utf16_units(prefix)
    tail = tail_utf16(clean, tail_budget)
    # 在尾部前 25% 区间寻找换行或句末标点，避免半句话或半个词开篇。
    search_limit = min(len(tail) // 4, 240)
    cut = -1
    newline_pos = tail.find("\n", 0, search_limit)
    if newline_pos >= 0:
        cut = newline_pos + 1
    else:
        for idx in range(search_limit):
            if tail[idx] in _SENTENCE_BREAKS:
                cut = idx + 1
                break
    if 0 < cut < len(tail):
        tail = tail[cut:].lstrip()
    return prefix + tail + suffix


def is_message_not_modified(error: BaseException) -> bool:
    if isinstance(error, BadRequest):
        return "message is not modified" in str(error).lower()
    if isinstance(error, TelegramError):
        return "message is not modified" in str(error).lower()
    return False


def is_edit_unrecoverable(error: BaseException) -> bool:
    if not isinstance(error, TelegramError):
        return False
    msg = str(error).lower()
    return (
        "message to edit not found" in msg
        or "message can't be edited" in msg
        or "message_id_invalid" in msg
    )


def extract_retry_after(error: RetryAfter, *, default_s: float = 1.0) -> float:
    td = getattr(error, "_retry_after", None)
    td_seconds = getattr(td, "total_seconds", None)
    if callable(td_seconds):
        val = td_seconds()
        if isinstance(val, (int, float)):
            return max(float(val), 0.1)
    import warnings
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        raw = getattr(error, "retry_after", None)
    if isinstance(raw, (int, float)):
        return max(float(raw), 0.1)
    total_seconds = getattr(raw, "total_seconds", None)
    if callable(total_seconds):
        val = total_seconds()
        if isinstance(val, (int, float)):
            return max(float(val), 0.1)
    return default_s


class TelegramBotRateCoordinator:
    """同一 Bot 实例的流式节流器与持久发送器共享 429 冷却窗口。"""

    def __init__(self) -> None:
        self.bot_cooldown_until: float = 0.0
        self.chat_cooldown_until: dict[int, float] = {}

    def cooldown_until(self, chat_id: int) -> float:
        return max(self.bot_cooldown_until, self.chat_cooldown_until.get(chat_id, 0.0))

    def record_cooldown(
        self,
        chat_id: int,
        delay_s: float,
        *,
        now: float,
        bot_wide: bool = False,
    ) -> float:
        until = now + max(delay_s, 0.0)
        self.chat_cooldown_until[chat_id] = max(
            self.chat_cooldown_until.get(chat_id, 0.0),
            until,
        )
        if bot_wide:
            self.bot_cooldown_until = max(self.bot_cooldown_until, until)
        if len(self.chat_cooldown_until) > _THROTTLE_PRUNE_THRESHOLD:
            for cid, deadline in list(self.chat_cooldown_until.items()):
                if deadline <= now:
                    self.chat_cooldown_until.pop(cid, None)
        return until


class TelegramStreamPacer:
    """复刻 Memoh 的流式三层防限流：单会话时间门控 + 同 Bot 令牌桶(1/s 突发 3) + 429 虚拟时间戳平移。"""

    def __init__(
        self,
        coordinator: TelegramBotRateCoordinator | None = None,
        *,
        draft_interval_s: float = 0.3,
        group_edit_interval_s: float = 5.0,
        typing_interval_s: float = 4.0,
        bot_rate_per_s: float = 1.0,
        bot_burst: float = 3.0,
    ) -> None:
        self.coordinator = coordinator or TelegramBotRateCoordinator()
        self.draft_interval_s = draft_interval_s
        self.group_edit_interval_s = group_edit_interval_s
        self.typing_interval_s = typing_interval_s
        self._bot_rate = bot_rate_per_s
        self._bot_burst = bot_burst
        self._tokens = bot_burst
        self._last_refill: float | None = None
        self._next_draft_at: dict[int, float] = {}
        self._next_group_edit_at: dict[int, float] = {}
        self._next_typing_at: dict[int, float] = {}

    def _refill(self, now: float) -> None:
        if self._last_refill is None:
            self._last_refill = now
            self._tokens = self._bot_burst
            return
        elapsed = max(0.0, now - self._last_refill)
        self._last_refill = now
        self._tokens = min(self._bot_burst, self._tokens + elapsed * self._bot_rate)

    def _gate_map_and_interval(self, kind: str) -> tuple[dict[int, float], float]:
        if kind == "draft":
            return self._next_draft_at, self.draft_interval_s
        if kind == "group_edit":
            return self._next_group_edit_at, self.group_edit_interval_s
        return self._next_typing_at, self.typing_interval_s

    def next_delay(self, chat_id: int, kind: str, *, now: float | None = None) -> float:
        """计算距离下一次允许发送流式请求还需等待的秒数（不消耗令牌）。"""
        ts = asyncio.get_running_loop().time() if now is None else now
        self._refill(ts)
        gate_map, _ = self._gate_map_and_interval(kind)
        ready_at = max(gate_map.get(chat_id, 0.0), self.coordinator.cooldown_until(chat_id))
        if kind in {"draft", "group_edit"} and self._tokens < 1.0:
            bucket_wait = (1.0 - self._tokens) / max(self._bot_rate, 1e-6)
            ready_at = max(ready_at, ts + bucket_wait)
        return max(0.0, ready_at - ts)

    def try_acquire(self, chat_id: int, kind: str, *, now: float | None = None) -> bool:
        """若当前已过门控且令牌桶充足则原子扣减并返回 True；否则非阻塞返回 False。"""
        ts = asyncio.get_running_loop().time() if now is None else now
        self._prune_expired(ts)
        self._refill(ts)
        gate_map, interval = self._gate_map_and_interval(kind)
        if ts + 1e-4 < max(gate_map.get(chat_id, 0.0), self.coordinator.cooldown_until(chat_id)):
            return False
        if kind in {"draft", "group_edit"}:
            if self._tokens + 1e-6 < 1.0:
                return False
            self._tokens = max(0.0, self._tokens - 1.0)
        gate_map[chat_id] = ts + interval
        return True

    def on_rate_limit(
        self,
        chat_id: int,
        kind: str,
        retry_after_s: float,
        *,
        now: float | None = None,
    ) -> float:
        """命中 429 时不 sleep，直接把下次允许时间戳拨到 retry_after 之后（虚拟时间戳平移）。"""
        ts = asyncio.get_running_loop().time() if now is None else now
        gate_map, interval = self._gate_map_and_interval(kind)
        delay = max(retry_after_s, interval)
        until = self.coordinator.record_cooldown(chat_id, delay, now=ts, bot_wide=False)
        gate_map[chat_id] = max(gate_map.get(chat_id, 0.0), until)
        return delay

    def _prune_expired(self, now: float) -> None:
        if (
            max(
                len(self._next_draft_at),
                len(self._next_group_edit_at),
                len(self._next_typing_at),
            )
            <= _THROTTLE_PRUNE_THRESHOLD
        ):
            return
        for deadlines in (self._next_draft_at, self._next_group_edit_at, self._next_typing_at):
            for cid, deadline in list(deadlines.items()):
                if deadline <= now:
                    deadlines.pop(cid, None)


class TelegramOutboundLimiter:
    """持久消息（deliver / 控制回执）的串行可靠限流器，与流式层共享冷却状态。"""

    def __init__(
        self,
        coordinator: TelegramBotRateCoordinator | None = None,
        *,
        send_interval_s: float = 1.1,
        edit_interval_s: float = 5.0,
        typing_interval_s: float = 4.0,
        global_interval_s: float = 0.05,
        retry_padding_s: float = 0.5,
        max_attempts: int = 5,
    ) -> None:
        self.coordinator = coordinator or TelegramBotRateCoordinator()
        self._send_interval_s = send_interval_s
        self._edit_interval_s = edit_interval_s
        self._typing_interval_s = typing_interval_s
        self._global_interval_s = global_interval_s
        self._retry_padding_s = retry_padding_s
        self._max_attempts = max_attempts
        self._chat_locks: weakref.WeakValueDictionary[int, asyncio.Lock] = (
            weakref.WeakValueDictionary()
        )
        self._typing_locks: weakref.WeakValueDictionary[int, asyncio.Lock] = (
            weakref.WeakValueDictionary()
        )
        self._global_lock = asyncio.Lock()
        self._next_chat_at: dict[int, float] = {}
        self._next_typing_at: dict[int, float] = {}
        self._next_global_at = 0.0

    async def run(
        self,
        chat_id: int | str,
        *,
        kind: str,
        label: str,
        action: Callable[[], Awaitable[_T]],
        max_attempts: int | None = None,
    ) -> _T:
        cid = int(chat_id)
        self._prune_expired(asyncio.get_running_loop().time())
        if kind == "typing":
            return await self._run_typing(cid, action=action)
        attempts = max_attempts or self._max_attempts
        lock = self._chat_locks.get(cid)
        if lock is None:
            lock = asyncio.Lock()
            self._chat_locks[cid] = lock
        async with lock:
            last_err: Exception | None = None
            for attempt in range(1, attempts + 1):
                await self._wait_for_chat_slot(cid)
                try:
                    result = await self._run_with_global_slot(action)
                    self._mark_used(cid, kind)
                    return result
                except RetryAfter as e:
                    last_err = e
                    delay = max(
                        extract_retry_after(e) + self._retry_padding_s,
                        self._interval(kind),
                    )
                    self._cooldown(cid, delay)
                    logger.warning(
                        "[telegram] %s 命中限流，按 retry_after 冷却 chat_id=%s attempt=%d/%d delay=%.1fs",
                        label,
                        cid,
                        attempt,
                        attempts,
                        delay,
                    )
                except (TimedOut, NetworkError) as e:
                    last_err = e
                    delay = min(0.8 * (2 ** (attempt - 1)), 8.0)
                    self._cooldown(cid, delay)
                    logger.warning(
                        "[telegram] %s 网络失败，准备重试 chat_id=%s attempt=%d/%d delay=%.1fs err=%s",
                        label,
                        cid,
                        attempt,
                        attempts,
                        delay,
                        e,
                    )
                if attempt >= attempts:
                    break
                await self._wait_for_chat_slot(cid)
            if last_err is not None:
                raise last_err
            raise RuntimeError(f"{label} failed without exception")

    async def _run_typing(
        self,
        chat_id: int,
        *,
        action: Callable[[], Awaitable[_T]],
    ) -> _T:
        lock = self._typing_locks.get(chat_id)
        if lock is None:
            lock = asyncio.Lock()
            self._typing_locks[chat_id] = lock
        async with lock:
            now = asyncio.get_running_loop().time()
            deadline = max(
                self._next_typing_at.get(chat_id, 0.0),
                self.coordinator.cooldown_until(chat_id),
            )
            wait_s = deadline - now
            if wait_s > 0:
                await asyncio.sleep(wait_s)
            try:
                result = await action()
                self._next_typing_at[chat_id] = (
                    asyncio.get_running_loop().time() + self._typing_interval_s
                )
                return result
            except RetryAfter as e:
                delay = extract_retry_after(e) + self._retry_padding_s
                now_after = asyncio.get_running_loop().time()
                until = self.coordinator.record_cooldown(chat_id, delay, now=now_after)
                self._next_typing_at[chat_id] = until
                raise

    async def _wait_for_chat_slot(self, chat_id: int) -> None:
        now = asyncio.get_running_loop().time()
        deadline = max(
            self._next_chat_at.get(chat_id, 0.0),
            self.coordinator.cooldown_until(chat_id),
        )
        wait_s = deadline - now
        if wait_s > 0:
            await asyncio.sleep(wait_s)

    async def _run_with_global_slot(
        self,
        action: Callable[[], Awaitable[_T]],
    ) -> _T:
        async with self._global_lock:
            now = asyncio.get_running_loop().time()
            wait_s = max(self._next_global_at, self.coordinator.bot_cooldown_until) - now
            if wait_s > 0:
                await asyncio.sleep(wait_s)
            try:
                return await action()
            finally:
                self._next_global_at = (
                    asyncio.get_running_loop().time() + self._global_interval_s
                )

    def _mark_used(self, chat_id: int, kind: str) -> None:
        now = asyncio.get_running_loop().time()
        self._next_chat_at[chat_id] = now + self._interval(kind)

    def _cooldown(self, chat_id: int, delay: float) -> None:
        now = asyncio.get_running_loop().time()
        until = self.coordinator.record_cooldown(chat_id, delay, now=now)
        self._next_chat_at[chat_id] = max(self._next_chat_at.get(chat_id, 0.0), until)
        self._next_global_at = max(self._next_global_at, now + self._global_interval_s)

    def _interval(self, kind: str) -> float:
        if kind == "edit":
            return self._edit_interval_s
        if kind == "typing":
            return self._typing_interval_s
        return self._send_interval_s

    def _prune_expired(self, now: float) -> None:
        if (
            max(len(self._next_chat_at), len(self._next_typing_at))
            <= _THROTTLE_PRUNE_THRESHOLD
        ):
            return
        for deadlines in (self._next_chat_at, self._next_typing_at):
            for cid, deadline in list(deadlines.items()):
                if deadline <= now:
                    deadlines.pop(cid, None)


def strip_chunk(
    text: str,
    entities: list[MessageEntity],
) -> tuple[str, list[MessageEntity]]:
    leading = len(text) - len(text.lstrip("\n"))
    trailing = len(text) - len(text.rstrip("\n"))
    if leading == 0 and trailing == 0:
        return text, entities

    end = len(text) - trailing if trailing else len(text)
    stripped = text[leading:end]
    if not stripped:
        return "", []

    stripped_utf16_len = len(stripped.encode("utf-16-le")) // 2
    adjusted: list[MessageEntity] = []
    for entity in entities:
        new_offset = entity.offset - leading
        new_end = new_offset + entity.length
        if new_end <= 0 or new_offset >= stripped_utf16_len:
            continue
        new_offset = max(0, new_offset)
        new_end = min(new_end, stripped_utf16_len)
        new_length = new_end - new_offset
        if new_length <= 0:
            continue
        adjusted.append(
            MessageEntity(
                type=entity.type,
                offset=new_offset,
                length=new_length,
                url=entity.url,
                language=entity.language,
                custom_emoji_id=entity.custom_emoji_id,
            )
        )
    return stripped, adjusted


def utf16_units(text: str) -> int:
    """计算字符串在 Telegram 协议中的 UTF-16 code units 长度。"""
    return len(text.encode("utf-16-le")) // 2


def truncate_utf16(text: str, max_units: int) -> str:
    """从头部按 UTF-16 code units 安全截断，不切断代理对。"""
    if max_units <= 0 or not text:
        return ""
    if utf16_units(text) <= max_units:
        return text
    used = 0
    out: list[str] = []
    for ch in text:
        u = 2 if ord(ch) > 0xFFFF else 1
        if used + u > max_units:
            break
        out.append(ch)
        used += u
    return "".join(out)


def tail_utf16(text: str, max_units: int) -> str:
    """从尾部按 UTF-16 code units 安全截取末尾片段，不切断代理对。"""
    if max_units <= 0 or not text:
        return ""
    if utf16_units(text) <= max_units:
        return text
    used = 0
    out: list[str] = []
    for ch in reversed(text):
        u = 2 if ord(ch) > 0xFFFF else 1
        if used + u > max_units:
            break
        out.append(ch)
        used += u
    out.reverse()
    return "".join(out)


def split_utf16_chunks(text: str, max_units: int = 4090) -> list[str]:
    """按 UTF-16 code units 安全分片纯文本（优先在换行处断开），密集 emoji 亦不超 4096 上限。"""
    cleaned = text.strip()
    if not cleaned:
        return []
    if utf16_units(cleaned) <= max_units:
        return [cleaned]
    chunks: list[str] = []
    rest = cleaned
    while rest:
        if utf16_units(rest) <= max_units:
            piece = rest.strip()
            if piece:
                chunks.append(piece)
            break
        prefix = truncate_utf16(rest, max_units)
        cut = len(prefix)
        nl = prefix.rfind("\n", max(1, cut // 2), cut)
        if nl > 0:
            cut = nl + 1
        piece = rest[:cut].strip()
        if piece:
            chunks.append(piece)
        rest = rest[cut:].lstrip()
    return chunks


_SHARED_CHAT_GATES_ATTR = "_akashic_telegram_chat_gates_v1"
_MAX_SHARED_CHAT_GATES = 512


def get_shared_chat_gate(chat_id: int) -> dict[str, Any]:
    """获取同进程跨 Telegram 插件共享的轻量 per-chat 发送锁与终态计数器（无跨插件导入耦合）。"""
    import sys
    from collections import OrderedDict

    table = getattr(sys, _SHARED_CHAT_GATES_ATTR, None)
    if not isinstance(table, OrderedDict):
        table = OrderedDict()
        setattr(sys, _SHARED_CHAT_GATES_ATTR, table)
    entry = table.get(chat_id)
    if isinstance(entry, dict) and isinstance(entry.get("lock"), asyncio.Lock):
        table.move_to_end(chat_id)
        return entry
    entry = {
        "lock": asyncio.Lock(),
        "sending_final": 0,
        "cooldown_until": 0.0,
    }
    table[chat_id] = entry
    while len(table) > _MAX_SHARED_CHAT_GATES:
        oldest_cid, oldest_entry = next(iter(table.items()))
        oldest_lock = oldest_entry.get("lock")
        if (
            isinstance(oldest_lock, asyncio.Lock) and oldest_lock.locked()
        ) or int(oldest_entry.get("sending_final", 0)) > 0:
            break
        table.pop(oldest_cid, None)
    return entry

"""Telegram media_group_id 滑动窗口相册聚合器与同会话严格 FIFO 顺序提交队列。"""

from __future__ import annotations

import asyncio
from collections import OrderedDict, deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
import logging
from typing import Generic, TypeVar

logger = logging.getLogger(__name__)

T = TypeVar("T")


@dataclass(slots=True)
class _PendingGroup(Generic[T]):
    chat_id: int
    media_group_id: str
    items: list[T] = field(default_factory=list)
    timer: asyncio.TimerHandle | None = None


class MediaGroupCollector(Generic[T]):
    """将同一会话短时间内到达的相同 media_group_id 消息聚合为一个批次，并与普通消息共用同一 FIFO 队列提交。"""

    def __init__(
        self,
        *,
        window_s: float = 0.7,
        max_items_per_group: int = 16,
        max_pending_groups: int = 128,
        max_chat_queues: int = 256,
        on_flush: Callable[[list[T]], Awaitable[None]],
        on_error: Callable[[list[T], Exception], Awaitable[None]] | None = None,
    ) -> None:
        self._window_s = max(0.0, float(window_s))
        self._max_items = max(1, int(max_items_per_group))
        self._max_groups = max(8, int(max_pending_groups))
        self._max_chat_queues = max(16, int(max_chat_queues))
        self._on_flush = on_flush
        self._on_error = on_error
        self._groups: dict[tuple[int, str], _PendingGroup[T]] = {}
        self._ready: OrderedDict[int, deque[list[T]]] = OrderedDict()
        self._locks: OrderedDict[int, asyncio.Lock] = OrderedDict()
        self._tasks: set[asyncio.Task[None]] = set()
        self._closed = False

    @property
    def enabled(self) -> bool:
        return self._window_s > 0.0

    def _ready_queue(self, chat_id: int) -> deque[list[T]]:
        q = self._ready.get(chat_id)
        if q is not None:
            self._ready.move_to_end(chat_id)
            return q
        q = deque()
        self._ready[chat_id] = q
        while len(self._ready) > self._max_chat_queues:
            oldest_cid, oldest_q = next(iter(self._ready.items()))
            oldest_lock = self._locks.get(oldest_cid)
            if oldest_q or (oldest_lock is not None and oldest_lock.locked()):
                break
            self._ready.pop(oldest_cid, None)
            self._locks.pop(oldest_cid, None)
        return q

    def _chat_lock(self, chat_id: int) -> asyncio.Lock:
        lock = self._locks.get(chat_id)
        if lock is not None:
            self._locks.move_to_end(chat_id)
            return lock
        lock = asyncio.Lock()
        self._locks[chat_id] = lock
        return lock

    def push(self, chat_id: int, media_group_id: str, item: T) -> bool:
        if self._closed or not self.enabled or not media_group_id:
            return False
        key = (chat_id, media_group_id)
        group = self._groups.get(key)
        if group is None:
            if len(self._groups) >= self._max_groups:
                oldest_key = next(iter(self._groups))
                self._schedule_flush(oldest_key)
            group = _PendingGroup(chat_id=chat_id, media_group_id=media_group_id)
            self._groups[key] = group
        if len(group.items) < self._max_items:
            group.items.append(item)
        if group.timer is not None:
            group.timer.cancel()
        if len(group.items) >= self._max_items:
            self._schedule_flush(key)
            return True
        loop = asyncio.get_running_loop()
        group.timer = loop.call_later(self._window_s, self._schedule_flush, key)
        return True

    async def submit_single_in_order(self, chat_id: int, item: T) -> None:
        if self._closed:
            return
        self._promote_chat_groups_to_ready(chat_id)
        self._ready_queue(chat_id).append([item])
        await self._drain_chat(chat_id, propagate_last_error=True)

    async def flush_chat(self, chat_id: int) -> None:
        self._promote_chat_groups_to_ready(chat_id)
        await self._drain_chat(chat_id, propagate_last_error=False)

    async def close(self, *, flush_pending: bool = False) -> None:
        self._closed = True
        chat_ids = {cid for cid, _ in self._groups} | set(self._ready.keys())
        for key in list(self._groups.keys()):
            batch = self._pop_batch(key)
            if flush_pending and batch:
                self._ready_queue(key[0]).append(batch)
        if flush_pending:
            for cid in list(chat_ids):
                await self._drain_chat(cid, propagate_last_error=False)
        else:
            for q in self._ready.values():
                q.clear()
        pending = list(self._tasks)
        self._tasks.clear()
        if not flush_pending:
            for task in pending:
                task.cancel()
        if pending:
            _ = await asyncio.gather(*pending, return_exceptions=True)

    def _promote_chat_groups_to_ready(self, chat_id: int) -> None:
        keys = [key for key in self._groups if key[0] == chat_id]
        if not keys:
            return
        q = self._ready_queue(chat_id)
        for key in keys:
            batch = self._pop_batch(key)
            if batch:
                q.append(batch)

    def _pop_batch(self, key: tuple[int, str]) -> list[T]:
        group = self._groups.pop(key, None)
        if group is None:
            return []
        if group.timer is not None:
            group.timer.cancel()
            group.timer = None
        return group.items

    def _schedule_flush(self, key: tuple[int, str]) -> None:
        batch = self._pop_batch(key)
        if not batch or self._closed:
            return
        chat_id = key[0]
        self._ready_queue(chat_id).append(batch)
        task = asyncio.create_task(
            self._drain_chat(chat_id, propagate_last_error=False),
            name=f"telegram-media-group:{chat_id}:{key[1]}",
        )
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _drain_chat(self, chat_id: int, *, propagate_last_error: bool) -> None:
        lock = self._chat_lock(chat_id)
        async with lock:
            q = self._ready.get(chat_id)
            while q:
                batch = q.popleft()
                try:
                    await self._on_flush(batch)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    if propagate_last_error and not q and len(batch) == 1:
                        raise
                    logger.exception("Telegram 批次冲刷失败")
                    if self._on_error is not None:
                        try:
                            await self._on_error(batch, exc)
                        except Exception:
                            logger.exception("Telegram 相册错误回执处理失败")

"""上下文构成：每次成功调用按来源估算各部分的份额，界面用实报输入按份额换算。"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sqlite3
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from collections.abc import Callable, Generator, Iterable, Mapping, Sequence
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

from .contract import ModelRequest, estimate_tokens

logger = logging.getLogger(__name__)
_MAX_PENDING = 64
_KEEP_DAYS = 31
_PRUNE_SECONDS = 3600.0
# 一轮明细的回包预算：每类最多列这么多来源，其余并成一项；来源名截断。
_SOURCES_PER_CATEGORY = 30
_LABEL_CHARS = 60

# 类别 -> 来源名 -> 估算 token；来源名为空表示这一类不再细分。
Parts = dict[str, dict[str, int]]


# 只求份额，用无状态的粗估；不借 driver 的估算器，免得覆盖它为在线预算留的增量缓存。
def _estimate(rows: Sequence[Mapping[str, Any]], tools: Sequence[Mapping[str, Any]]) -> int:
    return estimate_tokens(rows, tools, chars_per_token=3)


# 装配方给了逐来源拆分就按它算；没有时（标题、看图等旁路调用）按消息角色粗分。
def measure(request: ModelRequest) -> Parts:
    parts: Parts = {}

    def add(category: str, label: str, value: int) -> None:
        if value > 0:
            group = parts.setdefault(category, {})
            group[label] = group.get(label, 0) + value

    if request.sources:
        for source in request.sources:
            add(source.category, source.label, _estimate(source.rows, source.tools))
        return parts
    for row in request.messages:
        role = row.get("role")
        add("system" if role in ("system", "developer") else "assistant" if role == "assistant"
            else "tool_results" if role == "tool" else "user", "", _estimate((row,), ()))
    if request.system_prompt:
        add("system", "", _estimate(({"role": "system", "content": request.system_prompt},), ()))
    if request.tools:
        add("tools", "", _estimate((), request.tools))
    return parts


# 逐轮趋势只要六类合计，来源明细按需单独查。
def totals(parts: Mapping[str, Mapping[str, int]]) -> Parts:
    return {category: {"": sum(group.values())} for category, group in parts.items()}


# 一轮明细按预算截断：每类保留最大的若干来源，其余合成「其余 N 项」，总和不变。
def bounded(parts: Mapping[str, Mapping[str, int]]) -> Parts:
    result: Parts = {}
    for category, group in parts.items():
        ranked = sorted(group.items(), key=lambda item: -item[1])
        kept: dict[str, int] = {}
        for label, value in ranked[:_SOURCES_PER_CATEGORY]:
            name = label if len(label) <= _LABEL_CHARS else label[:_LABEL_CHARS - 1] + "…"
            kept[name] = kept.get(name, 0) + value
        rest = ranked[_SOURCES_PER_CATEGORY:]
        if rest:
            name = f"其余 {len(rest)} 项"
            # A real source may already use this display label.
            kept[name] = kept.get(name, 0) + sum(value for _, value in rest)
        result[category] = kept
    return result


class SQLiteReader:
    """每个文件保留一条只读连接；并发或嵌套读取不等待其他读者。"""

    def __init__(self, path: Path, *, factory: type[sqlite3.Connection] = sqlite3.Connection) -> None:
        self._path = path
        self._factory = factory
        self._lock = threading.Lock()
        self._connection: sqlite3.Connection | None = None
        self._identity: tuple[int, int] | None = None

    def _open(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self._path.absolute().as_uri() + "?mode=ro", uri=True,
                                     check_same_thread=False, factory=self._factory)
        connection.row_factory = sqlite3.Row
        return connection

    @contextmanager
    def read(self, stat: os.stat_result | None = None) -> Generator[sqlite3.Connection]:
        """文件替换后重开，退出时结束快照，避免阻塞 WAL 回收。"""
        if not self._lock.acquire(blocking=False):
            with closing(self._open()) as connection:
                yield connection
            return
        try:
            if stat is None:
                stat = self._path.stat()
            identity = stat.st_dev, stat.st_ino
            if self._connection is not None and self._identity != identity:
                self._connection.close()
                self._connection = None
            if self._connection is None:
                self._connection = self._open()
                self._identity = identity
            try:
                yield self._connection
            finally:
                self._connection.rollback()
        finally:
            self._lock.release()

    @contextmanager
    def warm(self, info: os.stat_result) -> Generator[sqlite3.Connection | None]:
        """只借已打开且空闲的同文件连接，不在事件循环中开库或等锁。"""
        if not self._lock.acquire(blocking=False):
            yield None
            return
        try:
            yield self._connection if self._identity == (info.st_dev, info.st_ino) else None
        finally:
            self._lock.release()

    def close(self) -> None:
        with self._lock:
            if self._connection is not None:
                self._connection.close()
                self._connection = None


class CompositionLog:
    """调用 ID 到构成份额；独立文件，旧版本不读它，删掉只是丢失历史构成。"""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._lock = threading.Lock()
        self._reader = SQLiteReader(path)
        self._pruned: float | None = None
        self._writer: sqlite3.Connection | None = None
        self._queue_lock = threading.Lock()
        self._slots = threading.BoundedSemaphore(_MAX_PENDING)
        self._worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="model-composition")
        self._tail: Future[None] | None = None
        self._closed = False

    def enqueue(self, call_id: str, compute: Callable[[], Parts]) -> None:
        """只接纳有空位的统计任务，回答不等磁盘或队列。"""
        with self._queue_lock:
            if self._closed or not self._slots.acquire(blocking=False):
                logger.warning("composition skipped: log closed or queue full")
                return
            try:
                self._tail = self._worker.submit(self._record, call_id, compute)
            except RuntimeError:
                self._slots.release()
                logger.warning("composition worker unavailable")

    def _record(self, call_id: str, compute: Callable[[], Parts]) -> None:
        """隔离单项统计失败，异常消息可能含请求内容。"""
        try:
            self.put(call_id, compute())
        except (Exception, asyncio.CancelledError) as error:
            logger.warning("composition write failed (%s)", type(error).__name__)
        finally:
            self._slots.release()

    def flush(self) -> None:
        """单线程按提交顺序执行，只等读取开始前已接纳的任务。"""
        with self._queue_lock:
            tail = self._tail
        if tail is not None:
            tail.result()

    def _write_connection(self) -> sqlite3.Connection:
        """持锁复用 WAL 写连接，文件删除后在下一次写入时重建。"""
        if self._writer is not None and not self._path.exists():
            self._writer.close()
            self._writer = None
        if self._writer is None:
            connection = sqlite3.connect(self._path, check_same_thread=False)
            try:
                _ = connection.execute(
                    "CREATE TABLE IF NOT EXISTS composition (call_id TEXT PRIMARY KEY, recorded_at TEXT NOT NULL, parts TEXT NOT NULL)")
                _ = connection.execute("CREATE INDEX IF NOT EXISTS composition_recorded ON composition (recorded_at)")
                # 丢最后几行构成只少几轮统计，NORMAL 提交不等 fsync。
                _ = connection.execute("PRAGMA journal_mode=WAL")
                _ = connection.execute("PRAGMA synchronous=NORMAL")
            except sqlite3.Error:
                connection.close()
                raise
            self._writer = connection
        return self._writer

    # 写入时每小时最多清一次超出保留期的行；失败由调用方记日志，不影响调用本身。
    def put(self, call_id: str, parts: Parts) -> None:
        now = datetime.now(UTC)
        with self._lock:
            connection = self._write_connection()
            with connection:
                _ = connection.execute("INSERT OR REPLACE INTO composition VALUES (?, ?, ?)",
                                       (call_id, now.isoformat(), json.dumps(parts, ensure_ascii=False)))
                if self._pruned is None or time.monotonic() - self._pruned >= _PRUNE_SECONDS:
                    _ = connection.execute("DELETE FROM composition WHERE recorded_at < ?",
                                           ((now - timedelta(days=_KEEP_DAYS)).isoformat(),))
                    self._pruned = time.monotonic()

    # 随模型 store 退役关闭常驻写连接。
    def close(self) -> None:
        with self._queue_lock:
            self._closed = True
        self._worker.shutdown(wait=True)
        self._reader.close()
        with self._lock:
            if self._writer is not None:
                self._writer.close()
                self._writer = None

    # 整个文件里最早一条的时间：界面据此说明从何时开始有构成。
    def first(self) -> str | None:
        self.flush()
        if not self._path.exists():
            return None
        with self._reader.read() as connection:
            return cast(str | None, connection.execute("SELECT min(recorded_at) FROM composition").fetchone()[0])

    # 某时刻之后最近的至多 limit 条构成；只读不持写锁，面板查询不拖住调用结算时的 put()。
    def since(self, moment: str, limit: int) -> list[tuple[str, Parts]]:
        self.flush()
        if not self._path.exists():
            return []
        with self._reader.read() as connection:
            rows = connection.execute(
                "SELECT call_id, parts FROM composition WHERE recorded_at >= ? ORDER BY recorded_at DESC LIMIT ?",
                (moment, limit))
            return [(call_id, cast(Parts, json.loads(parts))) for call_id, parts in rows]

    def get(self, call_ids: Iterable[str]) -> dict[str, Parts]:
        self.flush()
        ids = list(dict.fromkeys(call_ids))
        if not ids or not self._path.exists():
            return {}
        found: dict[str, Parts] = {}
        with self._lock:
            connection = self._write_connection()
            for start in range(0, len(ids), 500):
                chunk = ids[start:start + 500]
                rows = connection.execute(
                    f"SELECT call_id, parts FROM composition WHERE call_id IN ({','.join('?' * len(chunk))})", chunk)
                found.update((call_id, cast(Parts, json.loads(parts))) for call_id, parts in rows)
        return found

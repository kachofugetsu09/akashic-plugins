from __future__ import annotations

import asyncio
import json
import logging
import re
import sqlite3
import time
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Annotated, Literal, Self

from fastapi import FastAPI, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, model_validator

from core.common.file_io import run_file_io

from .static import current_runtime_commit

# 浏览器端打点：慢交互逐条落盘给夜间巡检算 p75 与回归；前端报错进运行日志，走现有报错巡检。
logger = logging.getLogger("akashic.web.client")

RETAIN_DAYS = 14
USAGE_DAYS = 30
USAGE_ROWS = 100_000
DAY_FILE_LIMIT = 32 * 1024 * 1024
_SHELL_UA = re.compile(r"AkashicShell/([\w.+-]{1,32})")
_CHROME_UA = re.compile(r"Chrome/(\d+)")

Ms = Annotated[float, Field(ge=0, le=600_000)]


class InteractionRecord(BaseModel):
    kind: Literal["interaction"]
    at: float
    action: str = Field(max_length=120)
    event: str = Field(max_length=32)
    duration: Ms
    input_delay: Ms
    processing: Ms
    presentation: Ms
    script: Ms | None = None
    style_layout: Ms | None = None
    render: Ms | None = None
    blocking: Ms | None = None
    script_source: str | None = Field(default=None, max_length=240)
    dom: int = Field(ge=0, le=10_000_000)
    width: int = Field(ge=0, le=20_000)
    touch: bool
    page_release: str | None = Field(default=None, max_length=64)


class ErrorRecord(BaseModel):
    kind: Literal["error"]
    at: float
    message: str = Field(max_length=1000)
    stack: str = Field(default="", max_length=6000)
    source: str = Field(default="", max_length=240)
    count: int = Field(default=1, ge=1, le=100_000)
    page_release: str | None = Field(default=None, max_length=64)


class DiagnosticsBatch(BaseModel):
    v: Literal[1] = 1
    records: list[Annotated[InteractionRecord | ErrorRecord, Field(discriminator="kind")]] = Field(max_length=200)


# 识别客户端：Android 壳在 UA 末尾带 AkashicShell/<版本>，其余按浏览器网页算。
def client_label(user_agent: str) -> str:
    shell = _SHELL_UA.search(user_agent)
    chrome = _CHROME_UA.search(user_agent)
    if shell is not None:
        return f"shell/{shell.group(1)}" + (f"+chrome{chrome.group(1)}" if chrome else "")
    form = "mobile" if "Mobile" in user_agent else "desktop"
    return f"web-{form}/chrome{chrome.group(1)}" if chrome else f"web-{form}"


class InteractionLog:
    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self._pruned: date | None = None

    # 按天追加 JSONL；跨天时顺手删掉超出保留期的文件，单日文件超限后丢弃新记录。
    def append(self, lines: list[str]) -> None:
        today = datetime.now(UTC).date()
        self.directory.mkdir(parents=True, exist_ok=True)
        if self._pruned != today:
            self._prune(today)
            self._pruned = today
        path = self.directory / f"{today.isoformat()}.jsonl"
        if path.exists() and path.stat().st_size > DAY_FILE_LIMIT:
            return
        with path.open("a", encoding="utf-8") as handle:
            _ = handle.write("".join(f"{line}\n" for line in lines))

    def _prune(self, today: date) -> None:
        cutoff = today - timedelta(days=RETAIN_DAYS)
        for path in self.directory.glob("*.jsonl"):
            try:
                day = date.fromisoformat(path.stem)
            except ValueError:
                continue
            if day < cutoff:
                path.unlink(missing_ok=True)


MAX_BYTES = 128 * 1024 * 1024
FLUSH_ROWS = 256
RETRY_ROWS = 512
CHECK_ROWS = 2000
FLUSH_SECONDS = 1.5
Identifier = Annotated[str, Field(min_length=1, max_length=160)]


class PageContext(BaseModel):
    host_build: Identifier | None = None
    chat_build: Identifier | None = None
    catalog_id: Identifier | None = None
    epoch: int | Identifier | None = None


class Health(BaseModel):
    dropped: int = Field(ge=0)
    send_failed: int = Field(ge=0)
    queue_len: int = Field(ge=0)


class Event(BaseModel):
    # 只索引通用维度。直方图、帧、阶段等随前端演进，保留在 payload。
    model_config = ConfigDict(extra="allow", allow_inf_nan=False)
    kind: Identifier | None = None
    at: int | None = Field(default=None, ge=0, le=253402300799999)
    event_id: Identifier | None = None
    action: Identifier | None = None
    plugin_id: Identifier | None = None
    session_id: str | None = None
    op_id: Identifier | None = None
    duration: float | None = Field(default=None, ge=0, le=86_400_000)
    buckets: list[Annotated[int, Field(ge=0, le=10_000_000)]] | None = Field(default=None, max_length=10)
    message: str = Field(default="", max_length=1000)
    stack: str = Field(default="", max_length=6000)
    source: str = Field(default="", max_length=240)
    count: int = Field(default=1, ge=1)


class BatchV2(BaseModel):
    v: Literal[2]
    channel: Literal["diag", "usage"]
    page_id: Identifier
    context: PageContext = Field(default_factory=PageContext)
    sent_wall_ms: int | None = Field(default=None, ge=0, le=253402300799999)
    health: Health | None = None
    records: list[Event] = Field(max_length=200)

    @model_validator(mode="after")
    def validate_batch(self) -> Self:
        for item in self.records:
            if self.channel == "usage":
                if not (item.event_id and item.event_id.strip() and item.session_id and item.session_id.strip()
                        and item.kind in ("view", "use", "inspect", "control")):
                    raise ValueError("usage requires event_id, session_id and a valid kind")
            elif not item.kind or (item.kind == "input_hist" and not any(item.buckets or [])):
                raise ValueError("invalid diagnostic event")
        return self


_SCHEMA = """
CREATE TABLE IF NOT EXISTS perf_events (
    received_ms INTEGER NOT NULL, at INTEGER NOT NULL, client TEXT, release TEXT,
    page_id TEXT, context TEXT, sent_wall_ms INTEGER,
    health TEXT, kind TEXT, action TEXT, plugin_id TEXT, op_id TEXT, duration REAL, payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS perf_received ON perf_events(received_ms);
CREATE INDEX IF NOT EXISTS perf_time ON perf_events(at);
CREATE INDEX IF NOT EXISTS perf_op ON perf_events(op_id) WHERE op_id IS NOT NULL;
"""

_USAGE_SCHEMA = """
CREATE TABLE IF NOT EXISTS usage_events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT, event_id TEXT NOT NULL UNIQUE,
    received_ms INTEGER NOT NULL, page_id TEXT, client TEXT, payload TEXT NOT NULL
)
"""


def _init_usage(db: sqlite3.Connection) -> None:
    with db:
        db.execute("BEGIN IMMEDIATE")
        columns = {row[1] for row in db.execute("PRAGMA table_info(usage_events)")}
        if columns and not {"seq", "client"} <= columns:
            db.execute("ALTER TABLE usage_events RENAME TO old_usage")
            db.execute(_USAGE_SCHEMA)
            client = "client" if "client" in columns else "NULL"
            db.execute(f"""
                INSERT INTO usage_events(seq, event_id, received_ms, page_id, client, payload)
                SELECT rowid, event_id, received_ms, page_id, {client}, payload FROM old_usage ORDER BY rowid
            """)
            db.execute("DROP TABLE old_usage")
        else:
            db.execute(_USAGE_SCHEMA)
        db.execute("CREATE INDEX IF NOT EXISTS usage_time ON usage_events(received_ms)")


def read_usage_events(path: Path, *, after_cursor: int = 0, limit: int = 100) -> dict[str, object]:
    limit = min(200, max(1, limit))
    empty: dict[str, object] = {"items": [], "next_cursor": after_cursor, "has_more": False,
                                "oldest_cursor": None, "gap_detected": False}
    if not path.is_file():
        return empty
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        if not {"seq", "client"} <= {row[1] for row in db.execute("PRAGMA table_info(usage_events)")}:
            return empty
        oldest = db.execute("SELECT MIN(seq) FROM usage_events").fetchone()[0]
        rows = db.execute("""
            SELECT seq, received_ms, client, page_id, payload FROM usage_events
            WHERE seq > ? ORDER BY seq LIMIT ?
        """, (after_cursor, limit + 1)).fetchall()
    items = [{"seq": seq, "received_ms": ts, "client": client, "page_id": page, "event": json.loads(payload)}
             for seq, ts, client, page, payload in rows[:limit]]
    return {"items": items, "next_cursor": items[-1]["seq"] if items else after_cursor,
            "has_more": len(rows) > limit, "oldest_cursor": oldest,
            "gap_detected": oldest is not None and 0 < after_cursor < oldest - 1}


class TelemetryStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._perf: list[tuple[object, ...]] = []
        self._usage: list[tuple[object, ...]] = []
        self._timer: asyncio.Task[None] | None = None
        self._lock = asyncio.Lock()
        self._pruned: date | None = None
        self._db: sqlite3.Connection | None = None
        self._closed = False
        self._since_check = 0
        self.write_failed = 0
        self.dropped = 0

    async def append(self, batch: BatchV2, client: str, release: str) -> None:
        now = time.time_ns() // 1_000_000
        context = batch.context.model_dump_json(exclude_none=True)
        health = batch.health.model_dump_json() if batch.health else None
        async with self._lock:
            if self._closed:
                self.dropped += len(batch.records)
                return
            for item in batch.records:
                payload = item.model_dump_json(exclude_unset=True)
                if batch.channel == "usage":
                    self._usage.append((item.event_id, now, batch.page_id, client, payload))
                else:
                    self._perf.append((
                        now, item.at if item.at is not None else now, client, release, batch.page_id,
                        context, batch.sent_wall_ms, health, item.kind, item.action,
                        item.plugin_id, item.op_id, item.duration, payload,
                    ))
                    health = None  # 每个信封只计一次
            if len(self._perf) + len(self._usage) >= FLUSH_ROWS:
                await self._flush_locked()
            elif batch.records and not self._timer:
                self._timer = asyncio.create_task(self._delayed_flush())

    async def _delayed_flush(self) -> None:
        await asyncio.sleep(FLUSH_SECONDS)
        await self.flush()

    async def flush(self) -> None:
        async with self._lock:
            await self._flush_locked()

    async def _flush_locked(self) -> None:
        if self._timer and self._timer is not asyncio.current_task():
            _ = self._timer.cancel()
        self._timer = None
        if not self._perf and not self._usage:
            return
        # 持锁到事务结束，只有写成功才清队列。写锁竞争时保留有界重试批次。
        try:
            await run_file_io(lambda: self._write(self._perf, self._usage))
        except (OSError, sqlite3.Error):
            self.write_failed += 1
            limit = 0 if self._closed else RETRY_ROWS
            self.dropped += max(0, len(self._perf) + len(self._usage) - limit)
            del self._perf[limit:]
            del self._usage[limit - len(self._perf):]
            logger.exception("telemetry write_failed=%d dropped=%d", self.write_failed, self.dropped)
            if not self._closed:
                self._timer = asyncio.create_task(self._delayed_flush())
        else:
            self._perf.clear()
            self._usage.clear()

    async def close(self) -> None:
        async with self._lock:
            self._closed = True
            try:
                await self._flush_locked()
            finally:
                if self._db is not None:
                    await run_file_io(self._db.close)
                    self._db = None

    def _write(self, perf: list[tuple[object, ...]], usage: list[tuple[object, ...]]) -> None:
        # run_file_io 不固定工作线程，连接始终由同一把异步锁串行使用。
        if self._db is None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            db = sqlite3.connect(self.path, check_same_thread=False)
            try:
                _ = db.executescript("PRAGMA busy_timeout=2000; PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL;" + _SCHEMA)
                _init_usage(db)
            except sqlite3.Error:
                db.close()
                raise
            self._db = db
        db = self._db
        today = datetime.now(UTC).date()
        written = self._since_check + len(perf)
        check_size = self._pruned != today or written >= CHECK_ROWS
        with db:
            _ = db.executemany("""
                INSERT INTO perf_events (received_ms, at, client, release, page_id, context, sent_wall_ms,
                    health, kind, action, plugin_id, op_id, duration, payload)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """, perf)
            _ = db.executemany("""
                INSERT OR IGNORE INTO usage_events(event_id, received_ms, page_id, client, payload) VALUES (?,?,?,?,?)
            """, usage)
            if self._pruned != today:
                cutoff = int(time.time() - RETAIN_DAYS * 86400) * 1000
                _ = db.execute("DELETE FROM perf_events WHERE received_ms < ?", (cutoff,))
                db.execute("DELETE FROM usage_events WHERE received_ms < ?", (int(time.time() - USAGE_DAYS * 86400) * 1000,))
                db.execute("""
                    DELETE FROM usage_events WHERE seq <= (
                        SELECT seq FROM usage_events ORDER BY seq DESC LIMIT 1 OFFSET ?
                    )
                """, (USAGE_ROWS,))
            if check_size:
                self._trim(db)
        self._since_check = 0 if check_size else written
        self._pruned = today

    @staticmethod
    def _trim(db: sqlite3.Connection) -> None:
        # 通常只读页计数。接近上限才扣除其他表及其索引，删除时复用空闲页。
        used = "SELECT (page_count-freelist_count)*page_size FROM pragma_page_count, pragma_freelist_count, pragma_page_size"
        if db.execute(used).fetchone()[0] <= MAX_BYTES:
            return
        other = db.execute("""
            SELECT coalesce(sum(pgsize),0) FROM dbstat
            WHERE name IN ('sqlite_schema', 'sqlite_sequence', 'usage_time', 'usage_events', 'sqlite_autoindex_usage_events_1')
        """).fetchone()[0]
        while db.execute(used).fetchone()[0] - other > MAX_BYTES:
            if not db.execute("""
                DELETE FROM perf_events WHERE rowid IN (
                    SELECT rowid FROM perf_events ORDER BY received_ms LIMIT 512
                )
            """).rowcount:
                break


def register_client_diagnostics(app: FastAPI, workspace: Path) -> TelemetryStore:
    store = TelemetryStore(workspace / "diagnostics" / "telemetry.sqlite3")
    log = InteractionLog(workspace / "diagnostics" / "client")

    # 页面打开时取一次：记录里带的是页面代码的版本，部署后还开着的旧页面不会算到新版本头上。
    @app.get("/api/client/diagnostics")
    async def client_diagnostics_info() -> dict[str, object]:
        return {
            "schema_versions": [1, 2], "release": await current_runtime_commit() or "",
            "server_health": {"write_failed": store.write_failed, "dropped": store.dropped},
        }

    @app.post("/api/client/diagnostics", status_code=204)
    async def client_diagnostics(batch: BatchV2 | DiagnosticsBatch, request: Request) -> Response:
        # 1. 交互落盘，附服务端时间、客户端与服务端版本
        # 2. 前端报错按 error 写运行日志，夜间报错巡检照常按指纹聚合
        if isinstance(batch, BatchV2) and len(await request.body()) > 49152:
            raise HTTPException(413, "telemetry batch exceeds 48 KiB")
        ua = request.headers.get("user-agent", "")
        client = client_label(ua)
        release = await current_runtime_commit() or ""
        if isinstance(batch, BatchV2):
            for item in batch.records:
                if item.kind == "error" and batch.channel == "diag":
                    logger.error(
                        "web.client_error client=%s release=%s plugin=%s action=%s op=%s count=%d source=%s: %s\n%s",
                        client, batch.context.host_build or release, item.plugin_id, item.action, item.op_id,
                        item.count, item.source, item.message, item.stack,
                    )
            await store.append(batch, client, release)
            return Response(status_code=204)

        shell = _SHELL_UA.search(ua)
        if shell:
            client = f"shell/{shell.group(1)}"
        received = datetime.now(UTC).isoformat(timespec="milliseconds")
        lines: list[str] = []
        for record in batch.records:
            if isinstance(record, ErrorRecord):
                logger.error(
                    "web.client_error client=%s release=%s count=%d source=%s: %s\n%s",
                    client, record.page_release or release, record.count, record.source,
                    record.message, record.stack,
                )
                continue
            document: dict[str, object] = {"ts": received, "client": client, "server_release": release, **record.model_dump(exclude_none=True)}
            lines.append(json.dumps(document, ensure_ascii=False, separators=(",", ":")))
        if lines:
            await run_file_io(lambda: log.append(lines))
        return Response(status_code=204)

    return store

"""值班主循环：收事件、攒批给值班员判断、落记录、该叫的时候叫醒主 Agent。"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import time
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta
from functools import cached_property
from pathlib import Path
from uuid import uuid4
from zoneinfo import ZoneInfo

from agent.plugin_composition import Context
from core.common.file_io import run_file_io
from infra.persistence.json_store import atomic_save_json, load_json

from plugins.ledger.contract import MESSAGE_CATALOG
from plugins.models.contract import (
    CHAT_MODELS,
    MODEL_CATALOG,
    ChatModelSelection,
    ModelError,
    ModelRequest,
)
from plugins.programmatic.contract import PROGRAMMATIC

from . import loops as watch_loops
from . import orders as watch_orders
from . import panel, questions, recent, scripts, timeline, trail, wake
from . import patterns as watch_patterns
from .events import (
    Event,
    EventLog,
    clip,
    load_places,
    name_places,
    normalize,
    parse_line,
    read_day,
    read_sources,
)
from .related import Evidence
from .settings import WAKE_MODEL, Config
from .watcher import (
    Call,
    Files,
    ModelFailure,
    ModelStats,
    Outcome,
    Reply,
    Verdict,
    judge,
)
from .watcher import standing as watch_standing

logger = logging.getLogger(__name__)
CHUNK, MAX_CHUNKS, WAKE_EVENTS = 40, 5, 6
PROFILE_LIMIT = 8000


@dataclass(slots=True)
class State:
    next_id: int = 1
    judged: int = 0
    offsets: dict[str, int] = field(default_factory=dict)
    # 来源名 → 它最近一条状态事件的编号
    current: dict[str, str] = field(default_factory=dict)
    # 合并相同状态时已接纳但未另写正文的 (来源 → key → 事件编号)，随事件保留期清理
    aliases: dict[str, dict[str, str]] = field(default_factory=dict)
    wakes: list[str] = field(default_factory=list)
    orders_checked: str | None = None
    review_day: str | None = None
    last_agent: str | None = None
    last_digest_at: str | None = None
    last_recap_until: str | None = None
    review_tries: int = 0
    dream_day: str | None = None
    # 上一次专门回看问题是什么时候
    question_at: str | None = None
    # 时间线记到哪了：他说的话按时间、状态事件按编号
    said_until: str | None = None
    timeline_event: int = 0
    # 声明式后台 Loop 调度、客观运行统计与工作区覆盖快照指纹
    loop_days: dict[str, str] = field(default_factory=dict)
    loop_last: dict[str, str] = field(default_factory=dict)
    loop_tries: dict[str, int] = field(default_factory=dict)
    loop_runs: dict[str, list[dict[str, object]]] = field(default_factory=dict)
    loop_hashes: dict[str, str] = field(default_factory=dict)
    watch_md_hash: str = ""


class Runtime:
    def __init__(self, ctx: Context, config: Config, *, watch_enabled: bool = True) -> None:
        self.ctx = ctx
        self.config = config
        self.watch_enabled = watch_enabled
        self.root = ctx.workspace_root("watch")
        self.zone = ZoneInfo(config.timezone)
        self.log = EventLog(self.root)
        self.files = Files(ctx.runtime.workspace, ("memory", "watch"))
        self._state_path = ctx.data_root / "state.json"
        self._lock = asyncio.Lock()
        self._incoming = asyncio.Event()
        self._save_lock = asyncio.Lock()
        saved = load_json(self._state_path, {}, domain="watch")
        self.state = State(**{key: value for key, value in saved.items() if key in State.__slots__})
        # 旧版 state.json 一次性兼容迁移：独立待看/对话收尾游标继承历史 last_agent
        if "last_digest_at" not in saved and self.state.last_agent:
            self.state.last_digest_at = self.state.last_agent
        if "last_recap_until" not in saved and self.state.last_agent:
            self.state.last_recap_until = self.state.last_agent
        # 旧版 state.json 一次性兼容迁移：避免升级当天重复执行整条夜间链
        if not self.state.loop_days:
            if self.state.review_day:
                for name in ("curate", "meta", "explore"):
                    self.state.loop_days[name] = self.state.review_day
            if self.state.dream_day:
                self.state.loop_days["memory"] = self.state.dream_day
        self.state.next_id = max(self.state.next_id, self.log.last_number() + 1)
        self._keys: dict[tuple[str, str], str] = {}
        self._sync_keys(self.log.keys(), self.log.live_ids())
        self._nightly: asyncio.Task[None] | None = None
        self._manual: asyncio.Task[None] | None = None
        self._starting = False
        self._running_kind: str | None = None
        self._running_since: str | None = None
        self._running_run_id: str | None = None
        self._running_session_id: str | None = None
        self._last_agent_tick: str | None = None
        self._digest_failed_at: datetime | None = None
        self._question_failed_at: datetime | None = None
        self._approved_timing: list[str] | None = None
        self._active_agent_turns = 0
        self._rule_writer_active = 0
        self._contract_lock = asyncio.Lock()
        self._session_edits: dict[str, tuple[set[str], set[str], list[str]]] = {}
        self._retired_once_fallback: dict[str, str] = {}
        self._last_judge_failed = False

    @cached_property
    def evidence(self) -> Evidence:
        return Evidence(self.ctx.require(MESSAGE_CATALOG), self.config.target, self.root)

    def _sync_keys(self, log_keys: dict[tuple[str, str], str], live_ids: set[str]) -> None:
        cleaned_aliases: dict[str, dict[str, str]] = {}
        keys = dict(log_keys)
        for source, mapping in self.state.aliases.items():
            if not isinstance(mapping, dict):
                continue
            kept = {k: eid for k, eid in mapping.items() if eid in live_ids}
            if kept:
                cleaned_aliases[source] = kept
                for k, eid in kept.items():
                    keys.setdefault((source, k), eid)
        self.state.aliases = cleaned_aliases
        self._keys = keys

    def _is_once_fallback_retired(self, spec: watch_loops.LoopSpec) -> bool:
        expected = self._retired_once_fallback.get(spec.name)
        if not expected:
            return False
        try:
            cur = hashlib.sha256(spec.path.read_bytes()).hexdigest()
        except OSError:
            return True
        if cur != expected:
            self._retired_once_fallback.pop(spec.name, None)
            return False
        return True

    async def _next_sleep_seconds(self, now: datetime) -> float:
        default_s = max(5.0, float(self.config.interval_minutes * 60))
        if self._last_judge_failed:
            return default_s
        earliest: datetime | None = None
        try:
            def _probe() -> datetime | None:
                best: datetime | None = None
                watch_path = self.root / "WATCH.md"
                if watch_path.is_file():
                    parsed_orders = watch_orders.parse(watch_path.read_text(encoding="utf-8"))
                    after = datetime.fromisoformat(self.state.orders_checked) if self.state.orders_checked else now
                    if after.tzinfo is None and now.tzinfo is not None:
                        after = after.replace(tzinfo=now.tzinfo)
                    order_due = watch_orders.next_due(parsed_orders, after, now)
                    if order_due is not None:
                        best = order_due
                busy = self._busy()
                specs, _ = watch_loops.load_loops(self.root, now.date())
                active_specs = [spec for spec in specs if not self._is_once_fallback_retired(spec)]
                loop_due = watch_loops.next_due_at(
                    active_specs,
                    loop_days=self.state.loop_days,
                    loop_last=self.state.loop_last,
                    now=now,
                    review_at=self.config.review_at,
                    strictly_after_now=busy,
                )
                if loop_due is not None and (best is None or loop_due < best):
                    best = loop_due
                return best

            earliest = await run_file_io(_probe)
        except Exception:
            logger.debug("计算动态下一次唤醒间隔失败，回退默认间隔", exc_info=True)
            return default_s
        if earliest is None:
            return default_s
        delta = (earliest - now).total_seconds() + 1.0
        return max(5.0, min(default_s, delta))

    async def follow(self) -> None:
        # 只有这个协程消费新事件。流量再持续也不推迟原定的脚本巡检和 Loop。
        deadline = 0.0
        while True:
            full = time.monotonic() >= deadline
            self._incoming.clear()
            try:
                async with self.ctx.runtime_scope():
                    if full:
                        await self.tick(datetime.now(self.zone))
                    else:
                        _ = await self._judge_pending(datetime.now(self.zone))
            except Exception as error:
                # 一次轻唤醒失败不终止值班；事件留在原处，下一次再判。
                logger.exception("值班轻唤醒失败")
                _ = self.ctx.report_incident("watch_tick_failed", f"{type(error).__name__}: {error}"[:500])
            delay = await self._next_sleep_seconds(datetime.now(self.zone))
            due = time.monotonic() + delay
            deadline = due if full else min(deadline, due)
            try:
                _ = await asyncio.wait_for(self._incoming.wait(), timeout=deadline - time.monotonic())
            except TimeoutError:
                pass

    # 事件入口：其他插件经 WATCH_EVENTS 交事件，和文件来源落在同一处。
    async def emit(self, source: str, *, title: str = "", text: str = "", url: str = "", at: datetime | None = None,
                   state: bool = False, key: str = "") -> str:
        if not source.strip() or not (title.strip() or text.strip()):
            raise ValueError("事件需要来源名，以及标题或正文之一")
        raw = {"title": title, "text": text, "url": url, "at": at.isoformat() if at else "", "key": key}
        now = datetime.now(self.zone)
        added = await self._append([(source.strip(), raw, state)], now)
        if added:
            self._incoming.set()
        # 交过的 key、和当前状态一模一样的重复上报都不产生新事件，返回原来那条的编号
        name = source.strip()[:80]
        return added[0].id if added else self._keys.get((name, key[:300])) or self.state.current[name]

    # 事件落盘和读取游标在同一次保存里前进：中途崩溃最多重读一批，不会丢。
    async def _append(self, rows: Sequence[tuple[str, Mapping[str, object] | str, bool]], now: datetime, *,
                      offsets: dict[str, int] | None = None) -> list[Event]:
        async with self._lock:
            events: list[Event] = []
            merged_keys: dict[tuple[str, str], str] = {}
            latest = await run_file_io(lambda: self._current(now))
            places = await run_file_io(lambda: load_places(self.root))
            for source, raw, state in rows:
                event = name_places(normalize(self.state.next_id + len(events), source, raw, now, state), places)
                previous = latest.get(event.source)
                if event.key and (
                    (event.source, event.key) in self._keys
                    or (event.source, event.key) in merged_keys
                    or any(other.key == event.key and other.source == event.source for other in events)
                ):
                    continue
                # 状态没变的重复上报不算新事件，但保留期内仍需记住已接纳的 key 以防重试倒流
                if event.state and previous is not None and (previous.title, previous.text) == (event.title, event.text):
                    if event.key:
                        merged_keys[(event.source, event.key)] = previous.id
                    continue
                events.append(event)
                if event.state:
                    latest[event.source] = event
            written = False

            def append_and_mark() -> None:
                nonlocal written
                self.log.append(events, now)
                written = True

            try:
                await run_file_io(append_and_mark)
            finally:
                if written:
                    self._keys.update({(event.source, event.key): event.id for event in events if event.key})
                    for (src, k), eid in merged_keys.items():
                        self._keys[(src, k)] = eid
                        self.state.aliases.setdefault(src, {})[k] = eid
                    self.state.next_id += len(events)
                    self.state.current = {source: event.id for source, event in latest.items()}
                    if offsets is not None:
                        self.state.offsets = offsets
            await self._save()
            return events

    # 每个来源最近一条状态事件；事件过了保留期就不再算数。
    def _current(self, now: datetime) -> dict[str, Event]:
        found = {source: self.log.get(event_id, now) for source, event_id in self.state.current.items()}
        return {source: event for source, event in found.items() if event is not None}

    async def _save(self) -> None:
        async with self._save_lock:
            data = asdict(self.state)
            await run_file_io(lambda: atomic_save_json(self._state_path, data, domain="watch"))

    async def tick(self, now: datetime) -> None:
        # 1. 收进新事件，整理嘱托文件
        await self._ingest(now)
        try:
            await self._timeline(now)
        except Exception:
            # 时间线是给后台回合查的旁路，记不上不该让这一次值班停下；游标没动，下一次接着补。
            logger.exception("[skipped] 时间线这一次没有记上，下一次轻唤醒重试")
        orders = await self._judge_pending(now)
        # 3. 待看列表定时过一眼、声明式后台 Loop 调度与清理
        # 后台 Loop 各要数分钟：放到旁边跑，这段时间照常判事件、照常叫醒，只是不再另起待看过目
        if not self._busy():
            await self._digest(now)
            await self._question(now)
            if not self._busy():
                self._starting = True
                try:
                    if await self._loops_due(now):
                        self._nightly = await self.ctx.spawn(self._run_due_loops(now, orders), name="watch-loops")
                finally:
                    self._starting = False
        async with self._lock:
            log_keys, live_ids = await run_file_io(lambda: self._clean(now))
            self._sync_keys(log_keys, live_ids)
        await self._save()

    async def _judge_pending(self, now: datetime) -> list[watch_orders.Order]:
        orders = await run_file_io(lambda: watch_orders.maintain(self.root, now.date()))
        after = datetime.fromisoformat(self.state.orders_checked) if self.state.orders_checked else now
        timed = [order for order in orders if watch_orders.due(order, after, now)]
        pending = await run_file_io(lambda: self.log.since(self.state.judged, now))
        # 2. 有新事件或到点的嘱托才动用模型
        if pending or timed:
            limit = CHUNK * MAX_CHUNKS
            await self._judge(now, orders, timed, pending[:limit])
            if len(pending) > limit and not self._last_judge_failed:
                self._incoming.set()
        else:
            self.state.orders_checked = now.isoformat()
        return orders

    # 把上次以来他说的话和状态变化追加进时间线。第一次往回补到账本和事件文件够得着的地方。
    async def _timeline(self, now: datetime) -> None:
        if not self.config.target:
            return
        reader = self.ctx.require(MESSAGE_CATALOG).reader(self.config.target)
        since = datetime.fromisoformat(self.state.said_until) if self.state.said_until else now - timedelta(days=60)
        back = 1 if self.state.said_until else 14

        def work() -> tuple[list[recent.Turn], list[Event]]:
            said = [turn for turn in recent.read_turns(reader, now, (now - since).total_seconds() / 3600, 9000) if turn.kind == "user" and turn.at > since]
            known = [event for offset in range(back, -1, -1) for event in read_day(self.root, (now - timedelta(days=offset)).date()) if event.state]
            fresh = [event for event in known if event.number > self.state.timeline_event]
            timeline.append(self.root, timeline.rows(fresh, said, known, self.zone))
            return said, fresh
        said, fresh = await run_file_io(work)
        self.state.said_until = now.isoformat()
        self.state.timeline_event = max([self.state.timeline_event, *(event.number for event in fresh)])
        await self._save()

    # 事件全文与值班记录留十四天；待看列表三天没处理的条目自动清掉。
    def _clean(self, now: datetime) -> tuple[dict[tuple[str, str], str], set[str]]:
        self.log.prune(now, 14)
        _prune_dated(self.root / "inbox.md", now, 3)
        _prune_dated(self.root / "trail.md", now, trail.KEPT_DAYS)
        _prune_logs(self.root, now, 14)
        return self.log.keys(), self.log.live_ids()

    async def _ingest(self, now: datetime) -> None:
        offsets = dict(self.state.offsets)
        read = await run_file_io(lambda: read_sources(self.root, offsets))
        seen = [raw for _, raw in read if isinstance(raw, Mapping) and "observed" in raw]
        rows = [(source, raw, False) for source, raw in read if not (isinstance(raw, Mapping) and "observed" in raw)]
        _ = await run_file_io(lambda: questions.observe(self.root, seen, now.date()))
        for path in await run_file_io(lambda: scripts.find(self.root)):
            lines, failure = await scripts.run(self.ctx, path)
            # 脚本坏了也是一条事件，同一天只记一次，写它的主 Agent 会在待看里看到
            failed: list[Mapping[str, object] | str] = [{"title": "来源脚本运行失败", "text": failure, "key": f"failed:{now:%Y-%m-%d}"}] if failure else []
            rows += [(path.stem, raw, False) for raw in failed + [parse_line(line) for line in lines]]
        _ = await self._append(rows, now, offsets=offsets)

    async def _judge(self, now: datetime, orders: list[watch_orders.Order], timed: list[watch_orders.Order], pending: list[Event]) -> None:
        text, wake_orders = watch_orders.render(orders)
        standing, live = await self._context(now, text)
        checks = [Event(f"t{now:%Y%m%d%H%M}_{index}", "到点查看", now.isoformat(timespec="seconds"), order.text, "", "") for index, order in enumerate(timed, 1)]
        by_check = {event.id: order for event, order in zip(checks, timed, strict=False)}
        batch = checks + pending
        fired: dict[str, str] = {}
        wakes: list[Verdict] = []
        self._last_judge_failed = False
        for start in range(0, len(batch), CHUNK):
            chunk = batch[start:start + CHUNK]
            outcome = await self.route(now, standing, live, chunk)
            # 一次性定点只有一次机会。若此刻条件不合适，留给主 Agent 决定续约或撤销。
            for index, verdict in enumerate(outcome.verdicts):
                check = by_check.get(verdict.event.id)
                if check and not (check.standing or check.recurring) and verdict.to == "log":
                    outcome.verdicts[index] = Verdict(
                        verdict.event, "inbox", "一次性关注尚未核实，请续约或撤销：" + verdict.why, verdict.order,
                    )
            await self._record(now, outcome)
            if outcome.model is None:
                # 整条模型链都失败：这批留到下一次轻唤醒再判，并恢复默认间隔避免 5s 重试风暴
                self._last_judge_failed = True
                logger.warning("[paused] 值班模型链全部失败，这批事件留到下一轮再判：失败数=%s 本批=%s 条", len(outcome.failures), len(chunk))
                _ = self.ctx.report_incident("watch_models_failed", "; ".join(outcome.failures)[:500])
                break
            for verdict in outcome.verdicts:
                if verdict.to == "wake":
                    wakes.append(verdict)
                    if verdict.event.id in by_check:
                        fired[verdict.event.id] = by_check[verdict.event.id].raw
                    elif verdict.order is not None and 1 <= verdict.order <= len(wake_orders):
                        fired[verdict.event.id] = wake_orders[verdict.order - 1].raw
            numbers = [event.number for event in chunk if event.id[0] == "e"]
            self.state.judged = max([self.state.judged, *numbers])
            # 所有到点项均已落盘才推进时间，后一个分片失败时仍有机会补判。
            if start + len(chunk) >= len(checks):
                self.state.orders_checked = now.isoformat()
            await self._save()
        if wakes:
            delivered = await self._wake(now, wakes)
            completed = frozenset(fired[eid] for eid in delivered if eid in fired)
            if completed:
                _ = await run_file_io(lambda: watch_orders.maintain(self.root, now.date(), completed))

    # 值班员每次看到的现场，分成两段各占一条消息：前一段是很少变的（长期记忆、嘱托、判例），后一段每次都变（最近对话、用户状态、时间）。
    # 有的模型只在"最后一条消息之前的内容和上次完全一样"时才命中缓存，会变的东西混进前一段，整段就白算了。
    async def route(self, now: datetime, standing: str, live: str, batch: list[Event]) -> Outcome:
        """真实判定与影子验收共用此入口。所有交接、记账、状态更新都在调用方。"""
        lookup = {event.id: event for event in batch}
        async def search(query: str, days: int) -> str:
            try:
                rows = await run_file_io(lambda: self.evidence.related_talks(query, now, days=days))
            except Exception:
                logger.warning("查询原话失败", exc_info=True)
                return "原话暂不可用，不据此推断。"
            return "\n".join(row.line for row in rows) or "没有找到相关原话"

        return await judge(self._complete, self.config.watch_models or (None,), standing, live,
                           batch, self.files, lambda key: lookup.get(key) or self.log.get(key, now), 6, search)

    async def verify_rules(self, now: datetime, batch: list[Event]) -> list[Verdict]:
        raw = self.files.read_bounded("watch/WATCH.md")
        if raw is None:
            raise ValueError("无法读取 WATCH.md")
        text, _ = watch_orders.render(watch_orders.parse(raw))
        standing, live = await self._context(now, text)
        result = await self.route(now, standing, live, batch)
        if not result.model:
            raise ValueError("未取得有效判决：" + "；".join(result.failures)[:400])
        return result.verdicts

    async def _context(self, now: datetime, order_text: str) -> tuple[str, str]:
        turns = await self._turns(now)
        memory = self.files.text(self.config.memory_file) or ""
        cases = _tail(self.root / "cases.md", 20)
        profile_text = _clip_profile(self.files.read_bounded(self.config.profile_file) or "", PROFILE_LIMIT)
        standing = watch_standing(memory, profile_text, order_text, cases)
        live = "\n\n".join((
            "主 Agent 和用户最近的对话（从旧到新）：\n" + recent.render(turns, now),
            recent.stats(turns, now),
            "用户当前状态：\n" + await self._user_state(now),
            f"现在：{now:%Y-%m-%d %H:%M}（周{'一二三四五六日'[now.weekday()]}）",
        ))
        return standing, live

    async def _turns(self, now: datetime) -> list[recent.Turn]:
        if not self.config.target:
            return []
        reader = self.ctx.require(MESSAGE_CATALOG).reader(self.config.target)
        return await run_file_io(lambda: recent.read_turns(reader, now))

    # 各来源当前的状态事件，给用户信息入口用。
    async def states(self) -> list[Event]:
        now = datetime.now(self.zone)
        latest = await run_file_io(lambda: self._current(now))
        return [latest[source] for source in sorted(latest)]

    # 当前状态不另外去查：就是各来源交来的最近一条状态事件。
    async def _user_state(self, now: datetime) -> str:
        latest = await run_file_io(lambda: self._current(now))
        lines = [f"- [{source}] {event.at[5:16].replace('T', ' ')} 起：{clip(' — '.join(part for part in (event.title, event.text) if part), 400)}"
                 for source, event in sorted(latest.items())]
        return "\n".join(lines) or "（还没有来源报告过状态）"

    async def _complete(self, model_id: str | None, messages: Sequence[Mapping[str, object]], tools: Sequence[Mapping[str, object]]) -> Reply:
        # 宿主遇到不可用的模型会悄悄换成默认模型；退避链要的是明确失败、换下一个。
        if model_id is not None and not any(
                model.model_id == model_id and model.kind == "chat" and model.availability == "available"
                for model in self.ctx.require(MODEL_CATALOG).snapshot().models):
            raise ModelFailure("模型未注册或当前不可用")
        try:
            async with asyncio.timeout(240), self.ctx.require(CHAT_MODELS).independent_execution(model_id=model_id) as execution:
                chat = execution.chat()
                response = await chat.complete(ModelRequest(messages=tuple(messages), tools=tuple(tools), max_attempts=2, max_retry_wait=20))
        except (RuntimeError, TimeoutError) as error:
            if ModelError.matches(error) or isinstance(error, TimeoutError):
                raise ModelFailure(str(error) or type(error).__name__) from error
            raise
        return Reply(
            response.content or "",
            tuple(Call(call.id, call.name, call.arguments) for call in response.tool_calls),
            model=chat.descriptor.model or model_id or "default",
            usage=response.usage,
        )

    # 值班记录：每条事件的去向与理由，按天存成可读的文件；待看的另记一份给主 Agent。
    async def _record(self, now: datetime, outcome: Outcome) -> None:
        def write() -> None:
            (self.root / "log").mkdir(parents=True, exist_ok=True)
            with (self.root / "log" / f"{now:%Y-%m-%d}.md").open("a", encoding="utf-8") as file:
                for failure in outcome.failures:
                    file.write(f"- {now:%H:%M} 模型失败：{failure}\n")
                for stat in outcome.usage.values():
                    file.write(f"- {now:%H:%M} 值班模型：{_format_usage(stat)}\n")
                for verdict in outcome.verdicts:
                    event = verdict.event
                    file.write(f"- {now:%H:%M} #{event.id} [{event.source}] {clip(event.title or event.text, 90)} → {verdict.to}"
                               + (f"｜{verdict.why}" if verdict.why else "") + f"（{outcome.model}）\n")
            _inbox(self.root, now, [verdict for verdict in outcome.verdicts if verdict.to == "inbox"])
            # 叫醒判定在游标推进前先落入待看列表，避免提交游标后、进入 _wake 前中断导致叫醒丢失（ADR 0149 / #2103）
            _inbox(self.root, now, [verdict for verdict in outcome.verdicts if verdict.to == "wake"], "值班员认为该叫醒，待交接")
        await run_file_io(write)

    async def _scene(self, now: datetime) -> wake.Scene:
        turns = await self._turns(now)
        channel, _, chat_id = self.config.target.partition(":")
        landed, settled = await run_file_io(lambda: (questions.stats(self.root), questions.marks(self.root)))
        approved = list(self._approved_timing) if self._active_agent_turns > 0 and self._approved_timing is not None else None
        guidance = _extract_guidance(self.files.read_bounded("watch/WATCH.md") or "", approved_timing=approved)
        return wake.Scene(now, await self._user_state(now), recent.render(turns, now, 4000), "\n".join(filter(None, (recent.stats(turns, now), landed))),
                          count_items(self.root / "inbox.md"), count_notes(self.root / "notes.md"), channel, chat_id,
                          str(self.root.parent), "\n".join(filter(None, (await run_file_io(lambda: trail.render(self.root)), settled))),
                          count_items(self.root / "questions.md"), guidance=guidance)

    # 额度管的是值班员替外部事件做的叫醒。主 Agent 自己约的到点查看、标了紧急的事不受限，前者也不占额度。
    async def _wake(self, now: datetime, verdicts: list[Verdict]) -> set[str]:
        recent_wakes = [stamp for stamp in self.state.wakes if datetime.fromisoformat(stamp) > now - timedelta(hours=24)]
        if len(recent_wakes) >= self.config.daily_wakes:
            held = [verdict for verdict in verdicts if not (verdict.urgent or _timed(verdict))]
            verdicts = [verdict for verdict in verdicts if verdict not in held]
            if held:
                # 额度用完：不丢，放进待看列表，并在值班记录里留一行，复盘时看得到
                logger.warning("[fallback] 今日叫醒额度已用完，叫醒改写进待看列表：额度=%s 事件=%s 条", self.config.daily_wakes, len(held))
                await run_file_io(lambda: (_inbox(self.root, now, held, "今日叫醒额度已用完；值班员认为该叫醒"), _note(
                    self.root, now, "没有叫醒：今日叫醒额度已用完，" + "、".join("#" + verdict.event.id for verdict in held) + " 改放进待看")))
            if not verdicts:
                return set()
        shown, rest = verdicts[:WAKE_EVENTS], verdicts[WAKE_EVENTS:]
        # 叫醒的事件也记进待看：主 Agent 处理完自己删掉；它这一轮没跑成或中途断了，事情还留在待看里
        await run_file_io(lambda: (_inbox(self.root, now, shown, "已为这件事叫醒你，处理完请删掉这一行"), _inbox(self.root, now, rest, "同批叫醒")))
        owed = await self._owed(now)
        prompt = wake.event_prompt(await self._scene(now), [(verdict.event, verdict.why) for verdict in shown], len(rest), owed)
        if any(not _timed(verdict) for verdict in verdicts):
            self.state.wakes = [*recent_wakes, now.isoformat()]
        await self._save()
        status = await self._run_agent(
            now,
            "wake",
            prompt,
            "叫醒主 Agent（" + "、".join("#" + verdict.event.id for verdict in shown) + "）",
            touches_inbox=True,
        )
        if status == "complete" and owed:
            self.state.last_recap_until = now.isoformat()
            await self._save()

        return {v.event.id for v in shown} if status == "complete" else set()

    # 上次完成对话收尾之后他说过话、现在已经停了半小时：那段对话还没人收尾。
    async def _owed(self, now: datetime) -> bool:
        said = [turn.at for turn in await self._turns(now) if turn.kind == "user"]
        last = datetime.fromisoformat(self.state.last_recap_until) if self.state.last_recap_until else None
        return bool(said) and (last is None or said[-1] > last) and now - said[-1] >= timedelta(minutes=30)

    # 待看列表和没收尾的对话由独立游标驱动，不被 wake 提前冲掉；digest_hours=0 时在每日复盘时刻后保留一次兜底。
    async def _digest(self, now: datetime) -> None:
        if self._digest_failed_at is not None and now - self._digest_failed_at < timedelta(hours=1):
            return
        last_digest = datetime.fromisoformat(self.state.last_digest_at) if self.state.last_digest_at else None
        if self.config.digest_hours > 0:
            if last_digest is not None and now - last_digest < timedelta(hours=self.config.digest_hours):
                return
        else:
            if self.config.review_at == "off":
                return
            target_min = watch_loops._resolve_daily_minutes(self.config.review_at, self.config.review_at)
            if target_min is None or now.hour * 60 + now.minute < target_min:
                return
            if last_digest is not None and last_digest.date() >= now.date():
                return
        fresh = await run_file_io(lambda: _fresh(self.root / "inbox.md", last_digest))
        owed = await self._owed(now)
        # 过目和收尾是主 Agent 的例行功课，间隔已经由 digest_hours / 每日兜底管住，不占叫醒额度
        if not fresh and not owed:
            return
        status = await self._run_agent(
            now,
            "inbox",
            wake.digest_prompt(await self._scene(now), fresh),
            "待看列表过一眼" if fresh else "对话收尾",
            touches_inbox=True,
        )
        if status == "complete":
            self.state.last_digest_at = now.isoformat()
            if owed:
                self.state.last_recap_until = now.isoformat()
            self._digest_failed_at = None
            await self._save()
        else:
            self._digest_failed_at = now

    # 没想明白的事到了回来看的日子：单独起一轮，只办最该看的那一个；这一次轻唤醒已经叫醒过主 Agent 就等下一次。
    async def _question(self, now: datetime) -> None:
        if self._question_failed_at is not None and now - self._question_failed_at < timedelta(hours=1):
            return
        last = datetime.fromisoformat(self.state.question_at) if self.state.question_at else None
        if not self.config.question_hours or self._last_agent_tick == now.isoformat() \
                or (last is not None and now - last < timedelta(hours=self.config.question_hours)):
            return
        status = await self._look(now, "")
        if status == "complete":
            self.state.question_at = now.isoformat()
            self._question_failed_at = None
            await self._save()
        elif status is not None:
            self._question_failed_at = now

    # 办账本里到期的一行：only 给了就只办那一种（并排回看接在每日复盘后面，不和别的行抢）。
    async def _look(self, now: datetime, only: str, *, track_running: bool = False) -> str | None:
        today = now.date()
        _ = await run_file_io(lambda: questions.seed(self.root, trail.visits(self.root), today))
        asked, known = await run_file_io(lambda: questions.due(self.root, today, only))
        if asked is None:
            return None
        clues, landed, kept = await run_file_io(lambda: (questions.evidence(self.root, today), questions.stats(self.root), questions.snapshot(self.root, asked.text)))
        material = await run_file_io(lambda: questions.side(self.root, today) if asked.kind == questions.JOIN else questions.sent(self.root, today) if asked.kind == questions.TRY else "")
        prompt = wake.question_prompt(await self._scene(now), asked.raw, asked.looks, clues, asked.kind, landed, kept, material)
        status = await self._run_agent(
            now,
            "question",
            prompt,
            "回看一行",
            free_rules=asked.kind in (questions.SAID, questions.CHANGE),
            touches_inbox=False,
            track_running=track_running,
            reverting=asked if asked.kind == questions.CHANGE else None,
        )
        if status == "complete":
            result = await run_file_io(lambda: questions.settle(self.root, asked, today, known))
            await run_file_io(lambda: _note(self.root, now, f"回看的一行：{result}｜{clip(asked.text, 80)}"))
        return status

    def _busy(self) -> bool:
        return self._starting or any(task is not None and not task.done() for task in (self._nightly, self._manual))

    async def list_loops(self, now: datetime | None = None) -> list[dict[str, object]]:
        cur = now or datetime.now(self.zone)
        specs, _ = await run_file_io(lambda: watch_loops.load_loops(self.root, cur.date()))
        return [
            {
                "name": spec.name,
                "label": spec.label,
                "schedule": spec.schedule,
                "enabled": spec.enabled,
                "source": spec.source,
                "context": list(spec.context),
                "expires": spec.expires,
            }
            for spec in specs
        ]

    async def loop_status(self, now: datetime | None = None) -> dict[str, object]:
        cur = now or datetime.now(self.zone)
        specs, warnings = await run_file_io(lambda: watch_loops.load_loops(self.root, cur.date()))
        items: list[dict[str, object]] = []
        for spec in specs:
            runs = self.state.loop_runs.get(spec.name) or []
            last_run = dict(runs[-1]) if runs else None
            items.append({
                "name": spec.name,
                "label": spec.label,
                "schedule": spec.schedule,
                "enabled": spec.enabled,
                "source": spec.source,
                "context": list(spec.context),
                "expires": spec.expires,
                "reasoning_effort": spec.reasoning_effort,
                "last_day": self.state.loop_days.get(spec.name),
                "last_run": last_run,
            })
        return {
            "watch_enabled": self.watch_enabled,
            "busy": self._busy(),
            "running_kind": self._running_kind if self._busy() else None,
            "running_since": self._running_since if self._busy() else None,
            "running_run_id": self._running_run_id if self._busy() else None,
            "running_session_id": self._running_session_id if self._busy() else None,
            "warnings": warnings,
            "loops": items,
        }

    async def known_loop_names(self, now: datetime | None = None) -> set[str]:
        cur = now or datetime.now(self.zone)
        specs, _ = await run_file_io(lambda: watch_loops.load_loops(self.root, cur.date()))
        return {spec.name for spec in specs}

    async def enabled_loop_names(self, now: datetime | None = None) -> set[str]:
        cur = now or datetime.now(self.zone)
        specs, _ = await run_file_io(lambda: watch_loops.load_loops(self.root, cur.date()))
        return {spec.name for spec in specs if spec.enabled}

    async def validate_run_target(self, kind: str, now: datetime | None = None) -> tuple[str | None, str | None]:
        """工具与面板 RPC 共用的准入校验：统一校验 watch_enabled、target 与别名目标启用状态。"""
        if not self.watch_enabled:
            return None, "错误：值班当前未开启（watch_enabled=false），无法启动 Loop"
        if not self.config.target:
            return None, "错误：尚未配置值班主对话（target），无法启动 Loop"
        cur = now or datetime.now(self.zone)
        specs, _ = await run_file_io(lambda: watch_loops.load_loops(self.root, cur.date()))
        by_name = {spec.name: spec for spec in specs}
        raw = kind.strip()
        if not raw:
            return None, "错误：缺少目标名称"
        if raw == "review" and "explore" in by_name:
            resolved = "explore"
        elif raw == "dream" and "memory" in by_name:
            resolved = "memory"
        else:
            resolved = raw.removeprefix("loop:")

        if raw in ("inbox", "question"):
            return raw, None
        if raw == "loops":
            if not any(spec.enabled and spec.schedule != "manual" for spec in specs):
                return None, "错误：当前没有可按链执行的已启用 Loop"
            return "loops", None
        if raw in ("review", "dream") and resolved == raw:
            return raw, None
        if resolved in by_name:
            if not by_name[resolved].enabled:
                return None, f"错误：Loop `{resolved}` 当前已停用，无法启动"
            return resolved, None
        available = [spec.name for spec in specs if spec.enabled] + ["loops", "inbox", "question"]
        return None, f"错误：未找到 Loop `{raw}`；可调用项：{', '.join(available)}"

    # 手动入口：支持 review / dream / inbox / question / loops 以及任意已启用的声明式 loop 名称。
    async def kick(self, kind: str) -> str:
        if self._busy():
            return "busy"
        now = datetime.now(self.zone)
        run_id = f"run-{now:%Y%m%d-%H%M%S}-{uuid4().hex[:6]}"
        self._starting = True
        self._running_kind = kind
        self._running_since = now.isoformat()
        self._running_run_id = run_id
        self._running_session_id = None
        try:
            self._manual = await self.ctx.spawn(self._kick(kind), name="watch-manual")
            return "started"
        except Exception:
            self._running_kind = None
            self._running_since = None
            self._running_run_id = None
            self._running_session_id = None
            raise
        finally:
            self._starting = False

    async def _kick(self, kind: str) -> None:
        now = datetime.now(self.zone)
        run_id = self._running_run_id or ""
        try:
            orders = await run_file_io(lambda: watch_orders.maintain(self.root, now.date()))
            specs, warnings = await run_file_io(lambda: watch_loops.load_loops(self.root, now.date()))
            by_name = {spec.name: spec for spec in specs}
            target_loop = kind.removeprefix("loop:")

            if kind == "loops":
                for spec in specs:
                    if spec.enabled and spec.schedule != "manual":
                        cur = datetime.now(self.zone)
                        latest_specs, latest_warnings = await run_file_io(
                            lambda c=cur: watch_loops.load_loops(self.root, c.date())
                        )
                        latest_spec = next((s for s in latest_specs if s.name == spec.name), None)
                        if latest_spec is not None and latest_spec.enabled:
                            self._running_kind = latest_spec.name
                            cur_orders = await run_file_io(lambda c=cur: watch_orders.maintain(self.root, c.date()))
                            loop_status = await self._execute_loop(
                                cur, latest_spec, cur_orders, latest_specs, latest_warnings, manual=True, run_id=run_id
                            )
                            if loop_status != "complete":
                                await run_file_io(
                                    lambda c=cur, name=latest_spec.name, st=loop_status: _note(
                                        self.root, c, f"手动全链中止：前置 Loop `{name}` 状态为 {st}，不再继续后续环节"
                                    )
                                )
                                break
            elif target_loop in by_name:
                spec = by_name[target_loop]
                if spec.enabled:
                    _ = await self._execute_loop(now, spec, orders, specs, warnings, manual=True, run_id=run_id)
                else:
                    await run_file_io(lambda: _note(self.root, now, f"手动触发跳过：Loop `{spec.name}` 当前已停用"))
            elif kind == "review":
                if "explore" in by_name:
                    if by_name["explore"].enabled:
                        _ = await self._execute_loop(now, by_name["explore"], orders, specs, warnings, manual=True, run_id=run_id)
                    else:
                        await run_file_io(lambda: _note(self.root, now, "手动复盘跳过：Loop `explore` 当前已停用"))
                else:
                    soon = [order.raw for order in watch_orders.expiring(orders, now.date())]
                    _ = await self._run_agent(
                        now,
                        "review",
                        wake.review_prompt(await self._scene(now), soon, self.config.profile_file),
                        "每日复盘（手动）",
                        track_running=True,
                    )
            elif kind == "dream":
                if "memory" in by_name:
                    if by_name["memory"].enabled:
                        _ = await self._execute_loop(now, by_name["memory"], orders, specs, warnings, manual=True, run_id=run_id)
                    else:
                        await run_file_io(lambda: _note(self.root, now, "手动整理记忆跳过：Loop `memory` 当前已停用"))
                else:
                    _ = await self._run_agent(
                        now,
                        "dream",
                        wake.dream_prompt(await self._scene(now), self.config.profile_file),
                        "整理记忆（手动）",
                        touches_inbox=False,
                        track_running=True,
                    )
            elif kind == "question":
                if await self._look(now, "", track_running=True) is None:
                    await run_file_io(lambda: _note(self.root, now, "回看一行：眼下没有到期的账本行"))
            elif kind == "inbox":
                fresh = await run_file_io(lambda: _fresh(self.root / "inbox.md", None))
                owed = await self._owed(now)
                status = await self._run_agent(
                    now,
                    "inbox",
                    wake.digest_prompt(await self._scene(now), fresh),
                    "待看列表过一眼（手动）",
                    touches_inbox=True,
                    track_running=True,
                )
                if status == "complete":
                    self.state.last_digest_at = now.isoformat()
                    if owed:
                        self.state.last_recap_until = now.isoformat()
                    self._digest_failed_at = None
            else:
                await run_file_io(lambda: _note(self.root, now, f"手动触发跳过：未找到 Loop `{kind}`"))
            await self._save()
        except Exception as error:
            logger.exception("[paused] 手动触发的后台回合中途失败")
            _ = self.ctx.report_incident("watch_agent_failed", f"{type(error).__name__}: {error}"[:500])
        finally:
            self._running_kind = None
            self._running_since = None
            self._running_run_id = None
            self._running_session_id = None

    async def _loops_due(self, now: datetime, chain_day: str | None = None) -> bool:
        specs, _ = await run_file_io(lambda: watch_loops.load_loops(self.root, now.date()))
        active_specs = [spec for spec in specs if not self._is_once_fallback_retired(spec)]
        due = watch_loops.due_loops(
            active_specs,
            loop_days=self.state.loop_days,
            loop_last=self.state.loop_last,
            now=now,
            review_at=self.config.review_at,
            chain_day=chain_day,
        )
        return bool(due)

    async def _run_due_loops(self, now: datetime, orders: list[watch_orders.Order]) -> None:
        run_id = f"chain-{now:%Y%m%d-%H%M%S}-{uuid4().hex[:6]}"
        self._running_since = now.isoformat()
        self._running_run_id = run_id
        self._running_session_id = None
        try:
            # 整条自动调度链锁定启动归属日，避免跨午夜后下游 after: 断链
            chain_day = f"{now:%Y-%m-%d}"
            ran: set[str] = set()
            for _ in range(16):
                cur = datetime.now(self.zone)
                specs, warnings = await run_file_io(lambda c=cur: watch_loops.load_loops(self.root, c.date()))
                active_specs = [spec for spec in specs if not self._is_once_fallback_retired(spec)]
                due = [
                    spec
                    for spec in watch_loops.due_loops(
                        active_specs,
                        loop_days=self.state.loop_days,
                        loop_last=self.state.loop_last,
                        now=cur,
                        review_at=self.config.review_at,
                        chain_day=chain_day,
                    )
                    if spec.name not in ran
                ]
                if not due:
                    break
                spec = due[0]
                ran.add(spec.name)
                self._running_kind = spec.name
                cur_orders = await run_file_io(lambda c=cur: watch_orders.maintain(self.root, c.date()))
                _ = await self._execute_loop(
                    cur, spec, cur_orders, specs, warnings, manual=False, chain_day=chain_day, run_id=run_id
                )
            await self._save()
        except Exception as error:
            logger.exception("[paused] 声明式后台 Loop 执行中途失败")
            _ = self.ctx.report_incident("watch_agent_failed", f"{type(error).__name__}: {error}"[:500])
        finally:
            self._running_kind = None
            self._running_since = None
            self._running_run_id = None
            self._running_session_id = None

    def _watched_fingerprints(self, now: datetime, *, include_inbox: bool = False) -> dict[str, str]:
        workspace_root = self.root.parent
        targets = [
            "watch/WATCH.md",
            "watch/cases.md",
            "watch/questions.md",
            "watch/patterns.md",
            "watch/sparks.md",
            "watch/notes.md",
            f"watch/journal/{now:%Y-%m-%d}.md",
            self.config.memory_file,
            self.config.profile_file,
        ]
        if include_inbox:
            targets.append("watch/inbox.md")
        result: dict[str, str] = {}
        for rel in targets:
            path = workspace_root / rel
            if not path.is_file():
                continue
            try:
                result[rel] = hashlib.sha256(path.read_bytes()).hexdigest()
            except OSError:
                continue
        loops_dir = self.root / "loops"
        if loops_dir.is_dir():
            for path in sorted(loops_dir.glob("*.md")):
                if path.name.startswith("."):
                    continue
                try:
                    result[f"watch/loops/{path.name}"] = hashlib.sha256(path.read_bytes()).hexdigest()
                except OSError:
                    continue
        sparks_dir = self.root / "sparks"
        if sparks_dir.is_dir():
            for path in sorted(sparks_dir.glob("*.md")):
                if not path.is_file() or path.name.startswith("."):
                    continue
                try:
                    result[f"watch/sparks/{path.name}"] = hashlib.sha256(path.read_bytes()).hexdigest()
                except OSError:
                    continue
        topics_dir = workspace_root / "memory" / "topics"
        if topics_dir.is_dir():
            for path in sorted(topics_dir.glob("*.md")):
                if not path.is_file() or path.name.startswith("."):
                    continue
                try:
                    result[f"memory/topics/{path.name}"] = hashlib.sha256(path.read_bytes()).hexdigest()
                except OSError:
                    continue
        sources_dir = self.root / "sources"
        # 来源目录仅统计脚本与配置文件，排除运行期持续追加的 .jsonl/.log/.db 数据文件
        source_exts = {".py", ".sh", ".js", ".ts", ".toml", ".json", ".yaml", ".yml"}
        if sources_dir.is_dir():
            for path in sorted(sources_dir.iterdir()):
                if not path.is_file() or path.name.startswith(".") or path.suffix.lower() not in source_exts:
                    continue
                try:
                    result[f"watch/sources/{path.name}"] = hashlib.sha256(path.read_bytes()).hexdigest()
                except OSError:
                    continue
        return result

    def _read_journal_handoff(self, now: datetime, chain_day: str | None) -> tuple[str, str]:
        today_key = f"{now:%Y-%m-%d}"
        if chain_day and chain_day != today_key:
            first_rel = f"watch/journal/{chain_day}.md"
            second_rel = f"watch/journal/{today_key}.md"
            first = (self.files.read_bounded(first_rel) or "").strip()
            second = (self.files.read_bounded(second_rel) or "").strip()
            chunks: list[str] = []
            refs: list[str] = []
            if first:
                chunks.append(f"### {chain_day}\n" + _clip_lines(first, 3200, from_tail=True))
                refs.append(first_rel)
            if second:
                chunks.append(f"### {today_key}\n" + _clip_lines(second, 3200, from_tail=True))
                refs.append(second_rel)
            return "\n\n".join(chunks), "、".join(refs)
        rel = f"watch/journal/{today_key}.md"
        return _clip_lines(self.files.read_bounded(rel) or "", 6000, from_tail=True), rel

    async def _execute_loop(
        self,
        now: datetime,
        spec: watch_loops.LoopSpec,
        orders: list[watch_orders.Order],
        specs: list[watch_loops.LoopSpec],
        warnings: list[str],
        *,
        manual: bool,
        chain_day: str | None = None,
        run_id: str = "",
    ) -> str:
        day_key = chain_day or f"{now:%Y-%m-%d}"
        ctx_set = set(spec.context)
        inject_inbox = "inbox" in ctx_set
        tracks_inbox = inject_inbox or spec.name == "meta"
        stream_stats = ""
        t0 = time.monotonic()
        before_fp: dict[str, str] = {}
        status = "error"
        pushed = False
        session_id = ""
        changed: list[str] = []
        tool_actions: list[str] = []

        # 记录本次执行前最近一次运行的归属日，用于日调度跨日重置重试计数；同时记录 once 启动时文件指纹防误停新版
        prev_runs = self.state.loop_runs.get(spec.name) or []
        prev_run_day = str(prev_runs[-1].get("day") or "") if prev_runs else ""
        once_start_digest: str | None = None
        if watch_loops.is_once_schedule(spec.schedule):
            try:
                once_start_digest = await run_file_io(lambda: hashlib.sha256(spec.path.read_bytes()).hexdigest())
            except OSError:
                once_start_digest = None

        try:
            # 执行前存档工作区 loop 定义与 WATCH.md，保证任何跨环改写前必有可回滚历史快照
            try:
                self.state.loop_hashes = await run_file_io(
                    lambda: watch_loops.snapshot_workspace_loops(self.root, self.state.loop_hashes, now)
                )
                self.state.watch_md_hash = await run_file_io(
                    lambda: watch_loops.snapshot_watch_md(self.root, self.state.watch_md_hash, now)
                )
            except OSError as error:
                logger.warning("[skipped] 执行前保存 watch/loops 或 WATCH.md 快照失败：%s", error)

            stream_stats = await run_file_io(lambda: watch_loops.build_stream_stats(self.root, now))
            q_stats, g_stats = await run_file_io(
                lambda: (questions.stats(self.root), questions.guess_summary(self.root, now.date()))
            )
            ledger_text = watch_loops.render_ledger(
                specs,
                self.state.loop_runs,
                now=now,
                warnings=warnings,
                question_stats=q_stats,
                guess_stats=g_stats,
                stream_stats=stream_stats,
            )
            await run_file_io(lambda: watch_loops.write_ledger(self.root, ledger_text))

            soon = [order.raw for order in watch_orders.expiring(orders, now.date())] if "expiring" in ctx_set else []
            raw_side = await run_file_io(lambda: questions.side(self.root, now.date())) if "side" in ctx_set else ""
            raw_journal, journal_label = (
                self._read_journal_handoff(now, chain_day) if "journal" in ctx_set else ("", "")
            )
            fitted = _fit_loop_context(
                ledger=ledger_text if "ledger" in ctx_set else "",
                orders=(self.files.read_bounded("watch/WATCH.md") or "") if "orders" in ctx_set else "",
                inbox=(self.files.read_bounded("watch/inbox.md") or "") if inject_inbox else "",
                notes=(self.files.read_bounded("watch/notes.md") or "") if "notes" in ctx_set else "",
                questions=(self.files.read_bounded("watch/questions.md") or "") if "questions" in ctx_set else "",
                patterns=(self.files.read_bounded("watch/patterns.md") or "") if "patterns" in ctx_set else "",
                sparks=(self.files.read_bounded("watch/sparks.md") or "") if "sparks" in ctx_set else "",
                side=raw_side,
                journal=raw_journal,
                today=now.date(),
            )

            prompt = wake.loop_prompt(
                await self._scene(now),
                spec,
                ledger=fitted["ledger"],
                stream_stats=stream_stats if "stream_stats" in ctx_set else "",
                expiring=soon,
                side=fitted["side"],
                orders=fitted["orders"],
                inbox_text=fitted["inbox"],
                notes_text=fitted["notes"],
                questions_text=fitted["questions"],
                patterns_text=fitted["patterns"],
                sparks_text=fitted["sparks"],
                journal_text=fitted["journal"],
                journal_label=journal_label,
                manual=manual,
                profile=self.config.profile_file,
                memory=self.config.memory_file,
            )
            inbox_before_meta = (self.files.read_bounded("watch/inbox.md") or "") if (spec.name == "meta" and not inject_inbox) else ""
            label = f"{spec.label}（手动）" if manual else spec.label
            resolved_model, _ = await self._resolve_loop_model(spec)
            before_fp = await run_file_io(lambda: self._watched_fingerprints(now, include_inbox=tracks_inbox))
            status, pushed, session_id = await self._run_agent_detail(
                now,
                f"loop-{spec.name}",
                prompt,
                label,
                skip_contract=False,
                free_rules=True,
                touches_inbox=inject_inbox,
                track_running=True,
                model_selection=resolved_model,
            )
            inbox_normalized = False
            if spec.name == "meta" and not inject_inbox:
                inbox_normalized = await run_file_io(
                    lambda: _normalize_added_inbox(self.root / "inbox.md", inbox_before_meta, now)
                )
            after_fp = await run_file_io(lambda: self._watched_fingerprints(now, include_inbox=tracks_inbox))
            fp_changed = sorted(
                key for key in set(before_fp) | set(after_fp)
                if before_fp.get(key) != after_fp.get(key)
            )
            session_mut = self._session_edits.pop(session_id, None)
            if session_mut is not None:
                edited_rel, shell_cmds, tool_actions = session_mut
                changed = [
                    key for key in fp_changed
                    if key in edited_rel
                    or any(panel.shell_command_may_write(cmd, key) for cmd in shell_cmds)
                    or (spec.name == "meta" and key == "watch/inbox.md" and inbox_normalized)
                ]
            else:
                changed = fp_changed
        except Exception as error:
            status = f"执行异常（{type(error).__name__}）"
            logger.exception("[paused] Loop %s 执行过程异常", spec.name)
            _ = self.ctx.report_incident("watch_agent_failed", f"loop {spec.name}: {type(error).__name__}: {error}"[:500])

        duration_s = time.monotonic() - t0
        # 执行后再快照一次，留存刚改出的新版本；快照失败绝不阻塞落账
        try:
            snap_now = datetime.now(self.zone)
            self.state.loop_hashes = await run_file_io(
                lambda: watch_loops.snapshot_workspace_loops(self.root, self.state.loop_hashes, snap_now)
            )
            self.state.watch_md_hash = await run_file_io(
                lambda: watch_loops.snapshot_watch_md(self.root, self.state.watch_md_hash, snap_now)
            )
        except OSError as error:
            logger.warning("[skipped] 执行后保存 watch/loops 或 WATCH.md 快照失败：%s", error)

        watch_loops.record_loop_run(
            self.state.loop_runs,
            spec.name,
            now=now,
            status=status,
            duration_s=duration_s,
            changed_files=changed,
            pushed=pushed,
            session_id=session_id,
            run_id=run_id,
            tool_actions=tool_actions,
        )

        is_once = watch_loops.is_once_schedule(spec.schedule)
        if is_once:
            prev_tries = int(self.state.loop_tries.get(spec.name, 0))
            tries = 0 if status == "complete" else (prev_tries if manual else prev_tries + 1)
            self.state.loop_tries[spec.name] = tries
            should_retire = status == "complete" or (not manual and tries >= 3)
            if should_retire:
                self.state.loop_tries[spec.name] = 0
                if status != "complete":
                    logger.warning("[paused] 一次性 Loop %s 连续 3 次没有成功，已自动退役：最后状态=%s", spec.name, status)
                done_at = datetime.now(self.zone).isoformat()
                self.state.loop_last[spec.name] = done_at
                workspace_loops_dir = (self.root / "loops").resolve()
                retired = False
                file_changed_during_run = False
                try:
                    if spec.path.resolve().parent == workspace_loops_dir:
                        if once_start_digest is not None and spec.path.is_file():
                            cur_digest = await run_file_io(lambda: hashlib.sha256(spec.path.read_bytes()).hexdigest())
                            file_changed_during_run = cur_digest != once_start_digest
                        if not file_changed_during_run:
                            retired = await run_file_io(
                                lambda: watch_loops.retire_once_loop(spec.path, expected_sha256=once_start_digest)
                            )
                except OSError:
                    retired = False
                if retired or file_changed_during_run:
                    self._retired_once_fallback.pop(spec.name, None)
                    if retired:
                        try:
                            self.state.loop_hashes = await run_file_io(
                                lambda: watch_loops.snapshot_workspace_loops(self.root, self.state.loop_hashes, datetime.now(self.zone))
                            )
                        except OSError:
                            pass
                else:
                    try:
                        digest = await run_file_io(lambda: hashlib.sha256(spec.path.read_bytes()).hexdigest())
                    except OSError:
                        digest = "missing"
                    self._retired_once_fallback[spec.name] = digest
        elif not manual:
            is_every = spec.schedule.startswith("every ")
            prev_tries = int(self.state.loop_tries.get(spec.name, 0))
            if not is_every and prev_run_day and prev_run_day != day_key:
                prev_tries = 0
            tries = 0 if status == "complete" else prev_tries + 1
            self.state.loop_tries[spec.name] = tries
            done = status == "complete" or tries >= 3
            if done:
                self.state.loop_tries[spec.name] = 0
                if status != "complete":
                    logger.warning("[paused] Loop %s 连续 3 次没有成功，本周期不再重试：最后状态=%s", spec.name, status)
                done_at = datetime.now(self.zone).isoformat()
                if is_every:
                    self.state.loop_last[spec.name] = done_at
                else:
                    self.state.loop_days[spec.name] = day_key
                    self.state.loop_last[spec.name] = done_at
                    if spec.name == "explore":
                        self.state.review_day = day_key
                    elif spec.name == "memory":
                        self.state.dream_day = day_key

        # 用最新运行结果刷新客观账本
        try:
            latest_specs, latest_warnings = await run_file_io(lambda: watch_loops.load_loops(self.root, now.date()))
            refreshed_q, refreshed_g = await run_file_io(
                lambda: (questions.stats(self.root), questions.guess_summary(self.root, now.date()))
            )
            refreshed = watch_loops.render_ledger(
                latest_specs,
                self.state.loop_runs,
                now=datetime.now(self.zone),
                warnings=latest_warnings,
                question_stats=refreshed_q,
                guess_stats=refreshed_g,
                stream_stats=stream_stats,
            )
            await run_file_io(lambda: watch_loops.write_ledger(self.root, refreshed))
        except OSError as error:
            logger.warning("[skipped] 刷新 watch/loop_ledger.md 失败：%s", error)
        await self._save()
        return status

    # 每一轮用自己的会话名：同一次轻唤醒里可能先后跑事件叫醒、待看过目和后台 Loop。
    async def _run_agent(
        self,
        now: datetime,
        kind: str,
        prompt: str,
        label: str,
        *,
        free_rules: bool = False,
        touches_inbox: bool = True,
        track_running: bool = False,
        reverting: questions.Question | None = None,
    ) -> str:
        status, _, _ = await self._run_agent_detail(
            now,
            kind,
            prompt,
            label,
            free_rules=free_rules,
            touches_inbox=touches_inbox,
            track_running=track_running,
            reverting=reverting,
        )
        return status

    async def _resolve_loop_model(self, spec: watch_loops.LoopSpec) -> tuple[ChatModelSelection, str | None]:
        """解析 Loop 的模型与可选推理档；指定 reasoning_effort 时自动绑定默认模型并校验能力支持。"""
        base = await self.ctx.require(CHAT_MODELS).resolve(WAKE_MODEL, self.config.model)
        if not spec.reasoning_effort:
            return base, base.reasoning_effort
        catalog = self.ctx.require(MODEL_CATALOG)
        snap = catalog.snapshot()
        model_id = base.model_id or snap.role_bindings.get("default")
        if not model_id:
            logger.warning("[watch/loops] Loop %s 请求 reasoning_effort=%s 但无可用默认模型，已回退默认选择", spec.name, spec.reasoning_effort)
            return base, base.reasoning_effort
        # 若目录元数据明确记录了该模型但能力列表为空，避免盲目透传高档推理参数导致驱动报错
        known_models = getattr(snap, "models", ()) or ()
        matched = next(
            (m for m in known_models if (getattr(m, "model_id", None) or getattr(m, "id", None)) == model_id),
            None,
        )
        if matched is not None:
            caps = getattr(matched, "capabilities", None)
            supported = (
                getattr(caps, "supported_reasoning_efforts", None)
                if caps is not None
                else getattr(matched, "supported_reasoning_efforts", None)
            )
            if supported is not None and len(supported) == 0:
                logger.warning(
                    "[watch/loops] Loop %s 的目标模型 %s 未声明支持的 reasoning_effort 能力，已回退基础配置",
                    spec.name, model_id,
                )
                return base, base.reasoning_effort
        candidate = ChatModelSelection(model_id=model_id, reasoning_effort=spec.reasoning_effort)
        try:
            validated = catalog.validate_chat_selection(candidate)
            return validated, validated.reasoning_effort
        except Exception as error:
            logger.warning(
                "[watch/loops] Loop %s 的 reasoning_effort=%s 不受模型 %s 支持（%s），已回退基础配置",
                spec.name, spec.reasoning_effort, model_id, error,
            )
            return base, base.reasoning_effort

    async def _run_agent_detail(
        self,
        now: datetime,
        kind: str,
        prompt: str,
        label: str,
        *,
        skip_contract: bool = False,
        free_rules: bool = False,
        touches_inbox: bool = True,
        track_running: bool = False,
        reverting: questions.Question | None = None,
        model_selection: ChatModelSelection | None = None,
    ) -> tuple[str, bool, str]:
        selection = model_selection or await self.ctx.require(CHAT_MODELS).resolve(WAKE_MODEL, self.config.model)
        session_id = f"programmatic:watch-{datetime.now(self.zone):%Y%m%d-%H%M%S}-{kind}"
        previous = datetime.fromisoformat(self.state.last_agent) if self.state.last_agent else None
        free = free_rules or any(turn.kind == "user" and (previous is None or turn.at > previous) for turn in await self._turns(now))
        if touches_inbox:
            self._last_agent_tick = now.isoformat()
        if track_running:
            self._running_session_id = session_id
        can_change_rules = skip_contract or free
        async with self._contract_lock:
            memory_before, orders_before, rows_before, inbox_before = (
                self.files.read_bounded(name) or ""
                for name in (self.config.memory_file, "watch/WATCH.md", "watch/questions.md", "watch/inbox.md")
            )
            scanned_timing = await run_file_io(lambda: self.files.scan_timing_rules("watch/WATCH.md"))
            # 重叠回合共享首次进入时的可信开口时机基线（流式全量扫描，不受截断上限影响），避免前序回合未验收修改污染后续并发回合的基线
            if self._active_agent_turns == 0:
                self._approved_timing = scanned_timing
            elif can_change_rules and self._rule_writer_active == 0 and self._approved_timing is not None:
                # 当前无其他有权改规矩的回合在途：磁盘上任何偏离可信基线的改动都来自前序无权回合的越权写入；
                # 在本回合启动前立即回滚，防止脏规矩污染本回合上下文或随本回合的合法 [改] 一并获批。
                if scanned_timing is None:
                    logger.warning("[skipped] 进入回合前读取 WATCH.md 开口时机基线失败，跳过预清理回滚")
                elif scanned_timing != self._approved_timing:
                    baseline = list(self._approved_timing)
                    cleaned = await run_file_io(
                        lambda: questions.contract(
                            self.root,
                            orders_before,
                            rows_before,
                            now.date(),
                            False,
                            baseline_timing=baseline,
                        )
                    )
                    if cleaned:
                        await run_file_io(lambda out=cleaned: _note(self.root, now, out))
                    orders_before = self.files.read_bounded("watch/WATCH.md") or ""
                    scanned_timing = await run_file_io(lambda: self.files.scan_timing_rules("watch/WATCH.md"))
            entry_timing = scanned_timing
            if entry_timing is not None and self._approved_timing is not None:
                approved_at_entry = list(self._approved_timing)
                pre_unapproved_added = [r for r in entry_timing if r not in approved_at_entry]
                pre_unapproved_removed = [r for r in approved_at_entry if r not in entry_timing]
            else:
                pre_unapproved_added = []
                pre_unapproved_removed = []
            self._active_agent_turns += 1
            if can_change_rules:
                self._rule_writer_active += 1
        writer_released = False
        contract_checked = False
        contract_outcome = ""
        try:
            # 开始时先记一行：面板上立刻看得到这一轮在跑，点开能看它走到哪一步；结束时同一个会话再记一行最终状态
            def begin() -> None:
                (self.root / "log").mkdir(parents=True, exist_ok=True)
                with (self.root / "log" / f"{now:%Y-%m-%d}.md").open("a", encoding="utf-8") as file:
                    file.write(f"- {now:%H:%M} {label}：进行中（会话 {session_id}）\n")
            await run_file_io(begin)
            try:
                status = await wake.run(self.ctx.require(PROGRAMMATIC), session_id, prompt, model_id=selection.model_id,
                                        reasoning_effort=selection.reasoning_effort, timeout=1800)
            except Exception as error:
                # 主 Agent 这一轮没跑起来：记下来，不影响后面的值班
                status = f"没有跑起来（{type(error).__name__}）"
                logger.warning("[paused] 主 Agent %s 回合没有跑起来，这一轮放弃：%s", kind, type(error).__name__)
                _ = self.ctx.report_incident("watch_agent_failed", f"{type(error).__name__}: {error}"[:500])

            if touches_inbox and status == "complete":
                self.state.last_agent = now.isoformat()
                await self._save()

            def write() -> None:
                (self.root / "log").mkdir(parents=True, exist_ok=True)
                with (self.root / "log" / f"{now:%Y-%m-%d}.md").open("a", encoding="utf-8") as file:
                    file.write(f"- {now:%H:%M} {label}：{status}（会话 {session_id}）\n")
                    # 记忆会被之后每一轮值班读到：它这一轮改了哪几行，留一行让人能翻到
                    for mark, line in _changed(memory_before, self.files.read_bounded(self.config.memory_file) or ""):
                        file.write(f"- {now:%H:%M} 记忆改动：{mark} {clip(line, 300)}\n")
            await run_file_io(write)
            looked, pushed, edited_paths = await self._leave_trail(now, label, status, session_id)
            async with self._contract_lock:
                other_rule_writers = self._rule_writer_active - (1 if can_change_rules else 0)
                if skip_contract:
                    latest_timing = await run_file_io(lambda: self.files.scan_timing_rules("watch/WATCH.md"))
                    if latest_timing is not None:
                        self._approved_timing = latest_timing
                    contract_outcome = ""
                    contract_checked = True
                elif other_rule_writers > 0 and "WATCH.md" not in edited_paths:
                    # 另有有权改规矩的并发回合（如 meta / free_rules）仍在途且本轮未触碰 WATCH.md，交由对方结束时基于共享基线验收
                    contract_outcome = ""
                    contract_checked = True
                else:
                    baseline = (
                        list(self._approved_timing)
                        if self._approved_timing is not None
                        else (list(entry_timing) if entry_timing is not None else None)
                    )
                    if baseline is None:
                        logger.warning("[skipped] WATCH.md 开口时机基线不可读，本轮跳过破坏性契约回滚")
                        contract_outcome = ""
                        contract_checked = True
                    else:
                        # 若进入前存在另一并发回合的未验收脏差异且至今仍未获批，先将其剥离，避免被本回合的新增 [改] 搭便车批准
                        if pre_unapproved_added or pre_unapproved_removed:
                            stale_added = {r for r in pre_unapproved_added if r not in baseline}
                            stale_removed = [r for r in pre_unapproved_removed if r in baseline]
                            if stale_added or stale_removed:
                                def _strip_pre_dirty() -> None:
                                    with questions.WATCH_IO_LOCK:
                                        wpath = self.root / "WATCH.md"
                                        cur = wpath.read_text(encoding="utf-8") if wpath.is_file() else ""
                                        cur_timing = questions.timing_rules(cur)
                                        lines = [
                                            row for row in cur.splitlines()
                                            if not (questions.TIMING in row and row.strip() in stale_added)
                                        ]
                                        rebuilt = "\n".join(lines).rstrip("\n") + "\n" + "".join(
                                            row + "\n" for row in stale_removed if row not in cur_timing
                                        )
                                        if rebuilt != cur:
                                            questions._atomic_write(wpath, rebuilt)
                                await run_file_io(_strip_pre_dirty)
                        # 契约不依赖穷举 shell 写命令白名单：只要无其他在途改规矩回合，始终以共享可信基线校验 WATCH.md 实际内容
                        contract_outcome = await run_file_io(
                            lambda: questions.contract(
                                self.root,
                                orders_before,
                                rows_before,
                                now.date(),
                                free,
                                baseline_timing=baseline,
                                reverting=reverting,
                            )
                        )
                        if contract_outcome and any(
                            marker in contract_outcome
                            for marker in ("已存下改动前后的样子", "已按快照改回", "已按回验改回")
                        ):
                            latest_timing = await run_file_io(lambda: self.files.scan_timing_rules("watch/WATCH.md"))
                            if latest_timing is not None:
                                self._approved_timing = latest_timing
                        contract_checked = True
                if can_change_rules:
                    self._rule_writer_active -= 1
                    writer_released = True
        finally:
            async with self._contract_lock:
                self._active_agent_turns -= 1
                if can_change_rules and not writer_released:
                    self._rule_writer_active -= 1
                if not contract_checked and self._active_agent_turns == 0:
                    if skip_contract:
                        latest_timing = await run_file_io(lambda: self.files.scan_timing_rules("watch/WATCH.md"))
                        if latest_timing is not None:
                            self._approved_timing = latest_timing
                    else:
                        baseline = (
                            list(self._approved_timing)
                            if self._approved_timing is not None
                            else (list(entry_timing) if entry_timing is not None else None)
                        )
                        if baseline is None:
                            logger.warning("[skipped] 异常退出时 WATCH.md 基线不可读，跳过破坏性契约回滚")
                        else:
                            try:
                                _ = await run_file_io(
                                    lambda: questions.contract(
                                        self.root,
                                        orders_before,
                                        rows_before,
                                        now.date(),
                                        False,
                                        baseline_timing=baseline,
                                    )
                                )
                            except Exception:
                                logger.warning("[skipped] 异常退出兜底验收 WATCH.md 契约失败", exc_info=True)
            if track_running and self._running_session_id == session_id:
                self._running_session_id = None
        shelve_outcome = (
            await run_file_io(lambda: questions.shelve(self.root, inbox_before, looked, now.date(), now=now))
            if touches_inbox
            else ""
        )
        for outcome in (contract_outcome, shelve_outcome):
            if outcome:
                await run_file_io(lambda out=outcome: _note(self.root, now, out))
        return status, pushed, session_id

    # 这一轮实际去了哪、留下了什么，记一行给下一轮：它是全新的会话，不记得这一轮。
    async def _leave_trail(self, now: datetime, label: str, status: str, session_id: str) -> tuple[bool, bool, set[str]]:
        try:
            reader = self.ctx.require(MESSAGE_CATALOG).reader(session_id)
            messages = await run_file_io(lambda: panel.read_tail_messages(reader))
            left = await run_file_io(lambda: panel.read_left(messages))
            edited_rel, shell_cmds, tool_actions = await run_file_io(
                lambda: panel.read_session_mutations(messages, self.root.parent)
            )
            self._session_edits[session_id] = (edited_rel, shell_cmds, tool_actions)
            if len(self._session_edits) > 64:
                self._session_edits.pop(next(iter(self._session_edits)))
            said_items = [item["text"] for item in left if item["kind"] == "said"]
            edited_paths = {str(item.get("path") or "") for item in left if item.get("kind") != "said" and item.get("path")}
            edited_paths.update(Path(p).name for p in edited_rel if p)
            if any(panel.shell_command_may_write(cmd, "watch/WATCH.md") for cmd in shell_cmds):
                edited_paths.add("WATCH.md")
            await run_file_io(lambda: (trail.record(self.root, now, label, status, trail.places(messages), left),
                                       questions.said(self.root, now, label, said_items)))
            return trail.pictured(messages), bool(said_items), edited_paths
        except Exception as error:
            logger.warning("[skipped] 这一轮的足迹没有记下，下一轮看不到它：%s", type(error).__name__)
            return True, False, set()


def _clip_lines(text: str, limit: int, *, from_tail: bool = True) -> str:
    """按完整行截断 Markdown 文本，保留结构并默认优先保留最新尾部内容。"""
    stripped = text.strip()
    if len(stripped) <= limit:
        return stripped
    lines = stripped.splitlines()
    picked: list[str] = []
    size = 0
    seq = reversed(lines) if from_tail else iter(lines)
    for line in seq:
        add = len(line) + (1 if picked else 0)
        if picked and size + add > limit:
            break
        if not picked and len(line) > limit:
            picked.append(line[:limit])
            size = limit
            break
        picked.append(line)
        size += add
    if from_tail:
        picked.reverse()
        return "（已省略部分早期条目）\n" + "\n".join(picked)
    return "\n".join(picked) + "\n（已省略后续条目）"


def _clip_questions(text: str, limit: int = 16000) -> str:
    """按分节截断 questions.md：保住顶部「我在数的」摘要，同时从尾部保留最新开放押注行。"""
    stripped = text.strip()
    if len(stripped) <= limit:
        return stripped
    own_lines: list[str] = []
    ledger_lines: list[str] = []
    in_own = False
    for line in stripped.splitlines():
        if line.startswith("#"):
            in_own = "我在数的" in line
        if in_own:
            own_lines.append(line)
        else:
            ledger_lines.append(line)
    if not own_lines or not ledger_lines:
        return _clip_lines(stripped, limit, from_tail=True)
    own_text = "\n".join(own_lines).strip()
    ledger_text = "\n".join(ledger_lines).strip()
    own_budget = min(len(own_text), max(1200, limit // 3))
    kept_own = _clip_lines(own_text, own_budget, from_tail=True) if len(own_text) > own_budget else own_text
    # 若顶部「我在数的」标题在尾截断中丢失，补回节标题
    if "我在数的" not in kept_own.splitlines()[0]:
        kept_own = f"{own_lines[0]}\n{kept_own}"
    rem = max(1200, limit - len(kept_own) - 2)
    kept_ledger = _clip_lines(ledger_text, rem, from_tail=True)
    return kept_own + "\n\n" + kept_ledger


def _clip_section_with_header(section: str, limit: int, *, from_tail: bool) -> str:
    if len(section) <= limit:
        return section
    lines = section.splitlines()
    if len(lines) <= 1:
        return section[:limit]
    header = lines[0]
    body_limit = max(120, limit - len(header) - 1)
    clipped_body = _clip_lines("\n".join(lines[1:]), body_limit, from_tail=from_tail)
    return f"{header}\n{clipped_body}"


def _clip_side(text: str, limit: int = 9000) -> str:
    """按结构化分段截断跨源并排摘要：保住跨源事件主体（按来源轮转抽样），绝不被尾部字面匹配挤空。"""
    stripped = text.strip()
    if len(stripped) <= limit:
        return stripped
    sections = [part.strip() for part in stripped.split("\n\n") if part.strip()]
    if not sections:
        return ""

    tagged: list[tuple[str, str]] = []
    has_events = False
    for sec in sections:
        first_line = sec.splitlines()[0]
        if "各来源记下的行" in first_line:
            kind = "events"
            has_events = True
        elif "说过的话" in first_line:
            kind = "spoken"
        elif "没看到内容" in first_line:
            kind = "unseen"
        elif "字面上对得上" in first_line:
            kind = "echoes"
        else:
            kind = "other"
        tagged.append((kind, sec))

    if not has_events:
        head, sep, tail = stripped.partition("\n\n")
        if not sep:
            return _clip_lines(stripped, limit, from_tail=True)
        head_budget = min(len(head), limit // 3)
        kept_head = _clip_lines(head, head_budget, from_tail=True) if len(head) > head_budget else head
        rem = max(800, limit - len(kept_head) - 2)
        kept_tail = _clip_lines(tail, rem, from_tail=True)
        return kept_head + "\n\n" + kept_tail

    non_event_caps = {
        "spoken": max(300, int(limit * 0.22)),
        "unseen": max(200, int(limit * 0.10)),
        "echoes": max(240, int(limit * 0.15)),
        "other": max(200, int(limit * 0.10)),
    }
    clipped: list[tuple[str, str]] = []
    non_event_used = 0
    for kind, sec in tagged:
        if kind == "events":
            clipped.append((kind, sec))
            continue
        cap = non_event_caps[kind]
        from_tail = kind != "echoes"
        kept = _clip_section_with_header(sec, cap, from_tail=from_tail)
        clipped.append((kind, kept))
        non_event_used += len(kept)

    sep_cost = 2 * max(0, len(clipped) - 1)
    events_budget = max(min(600, limit), limit - non_event_used - sep_cost)
    out: list[str] = []
    for kind, sec in clipped:
        if kind != "events":
            out.append(sec)
            continue
        if len(sec) <= events_budget:
            out.append(sec)
            continue
        lines = sec.splitlines()
        header = lines[0]
        body_lines = lines[1:]
        notice = "（已按来源均衡抽取近期跨源事件）"
        body_budget = max(min(200, events_budget), events_budget - len(header) - len(notice) - 2)
        sampled = questions.balance_event_lines(body_lines, body_budget)
        out.append("\n".join([header, notice, *sampled]) if sampled else header)
    return "\n\n".join(part for part in out if part)


_ORDER_TAG_PREFIX = re.compile(r"^-\s*(?:\[[^\]]+\]\s*)*")
_CALIBRATION_HINT = re.compile(r"开口时机[：:]|测量|采信|滞后|校准|口径")


def _extract_guidance(
    orders_text: str,
    limit: int = 1200,
    *,
    approved_timing: Sequence[str] | None = None,
) -> str:
    """从 WATCH.md 的「留意」节抽取当前生效的开口时机与测量校准规则（去重并限长，并发时优先采信已批准开口基线）。"""
    in_note = False
    seen: set[str] = set()
    candidates: list[str] = []
    if approved_timing is not None:
        for rule in approved_timing:
            line = rule.strip()
            if line and line not in seen:
                seen.add(line)
                candidates.append(line)
    for raw in orders_text.splitlines():
        line = raw.strip()
        if line.startswith("## "):
            in_note = "留意" in line
            continue
        if not in_note or not line.startswith("- "):
            continue
        body = _ORDER_TAG_PREFIX.sub("", line).strip()
        is_timing = body.startswith(("开口时机：", "开口时机:"))
        if is_timing:
            if approved_timing is not None:
                continue
        elif not _CALIBRATION_HINT.search(body):
            continue
        if line in seen:
            continue
        seen.add(line)
        candidates.append(line)

    kept: list[str] = []
    used = 0
    for line in candidates:
        extra = len(line) + (1 if kept else 0)
        if used + extra > limit:
            if not kept:
                kept.append(line[: max(20, limit - 1)] + "…")
            break
        kept.append(line)
        used += extra
    return "\n".join(kept)


def _clip_profile(text: str, limit: int = PROFILE_LIMIT) -> str:
    """按章节裁剪用户画像，超限时为「这阵子的」保底预留空间并至少保留第一条有效近况，且严格不超出 limit。"""
    stripped = text.strip()
    if len(stripped) <= limit:
        return stripped
    marker = "\n## 这阵子的"
    idx = stripped.find(marker)
    if idx == -1:
        clipped = _clip_lines(stripped, limit, from_tail=False)
        return clipped[:limit]
    head_part = stripped[:idx].rstrip()
    recent_part = stripped[idx + 1 :].strip()
    notice = "\n……（长期段已按容量裁剪，完整画像见用户专题）"
    sep = "\n\n"
    fixed_overhead = len(notice) + len(sep)
    if limit <= fixed_overhead + 80:
        return stripped[:limit]

    recent_reserve = min(len(recent_part), max(min(2000, (limit - fixed_overhead) // 2), (limit - fixed_overhead) // 3))
    head_budget = max(80, limit - fixed_overhead - recent_reserve)
    if len(head_part) > head_budget:
        kept_head = _clip_lines(head_part, head_budget, from_tail=False)
        if len(kept_head) > head_budget:
            kept_head = kept_head[:head_budget].rstrip()
    else:
        kept_head = head_part

    rem = max(60, limit - len(kept_head) - fixed_overhead)
    if len(recent_part) <= rem:
        kept_recent = recent_part
    else:
        recent_lines = recent_part.splitlines()
        title_line = recent_lines[0] if recent_lines else "## 这阵子的"
        kept_recent = _clip_lines(recent_part, rem, from_tail=False)
        # 防止超长单行近况导致只留下标题与省略提示：保底截断保留第一条非空正文
        body_lines = [ln for ln in recent_lines[1:] if ln.strip()]
        kept_body = [
            ln for ln in kept_recent.splitlines()[1:]
            if ln.strip() and not ln.strip().startswith(("……", "（已省略"))
        ]
        if body_lines and not kept_body:
            avail = max(20, rem - len(title_line) - 2)
            first_body = body_lines[0][: max(10, avail - 1)] + "…"
            kept_recent = f"{title_line}\n{first_body}"
        if len(kept_recent) > rem:
            kept_recent = kept_recent[: max(1, rem - 1)].rstrip() + "…"
    out = f"{kept_head}{notice}{sep}{kept_recent}"
    return out if len(out) <= limit else out[: max(1, limit - 1)].rstrip() + "…"


def _clip_orders(text: str, limit: int) -> str:
    """语义优先裁剪 WATCH.md：先保「留意」里的开口时机与校准规则，再保两节其余行，绝不默默切丢整节或重复注入。"""
    stripped = text.strip()
    if len(stripped) <= limit:
        return stripped
    notice = "\n……（已按优先级截断，完整全文见 watch/WATCH.md）"
    usable = max(200, limit - len(notice))

    preamble: list[str] = []
    wake_head = "## 叫醒我"
    note_head = "## 留意"
    wake_lines: list[str] = []
    note_lines: list[str] = []
    section = "pre"
    for raw in stripped.splitlines():
        line = raw.rstrip()
        s = line.strip()
        if s.startswith("## ") and "叫醒我" in s:
            wake_head = s
            section = "wake"
            continue
        if s.startswith("## ") and "留意" in s:
            note_head = s
            section = "note"
            continue
        if section == "pre":
            if s:
                preamble.append(line)
        elif section == "wake":
            if s:
                wake_lines.append(line)
        else:
            if s:
                note_lines.append(line)

    if not wake_lines and not note_lines:
        return _clip_lines(stripped, usable, from_tail=False)[:usable] + notice

    priority_notes: list[str] = []
    other_notes: list[str] = []
    for line in note_lines:
        body = _ORDER_TAG_PREFIX.sub("", line.strip()).strip()
        if body.startswith(("开口时机：", "开口时机:")) or _CALIBRATION_HINT.search(body):
            priority_notes.append(line)
        else:
            other_notes.append(line)

    # 先扣掉两节标题与最核心的开口时机/校准规则
    overhead = len(wake_head) + len(note_head) + 6
    kept_priority: list[str] = []
    used = overhead
    for line in priority_notes:
        if used + len(line) + 1 <= usable:
            kept_priority.append(line)
            used += len(line) + 1

    # 剩余空间在「叫醒我」与「留意」其余行之间分配（严格记录未选中行，回补绝不重复注入）
    rem = max(0, usable - used)
    wake_budget = int(rem * 0.58)
    kept_wake: list[str] = []
    skipped_wake: list[str] = []
    wake_used = 0
    for line in wake_lines:
        if wake_used + len(line) + 1 <= wake_budget:
            kept_wake.append(line)
            wake_used += len(line) + 1
        else:
            skipped_wake.append(line)

    note_rem = max(0, rem - wake_used)
    kept_other_notes: list[str] = []
    note_used = 0
    for line in other_notes:
        if note_used + len(line) + 1 <= note_rem:
            kept_other_notes.append(line)
            note_used += len(line) + 1

    # 如果「留意」没用完配额，从真实未选中的 skipped_wake 中回补
    leftover = max(0, note_rem - note_used)
    for line in skipped_wake:
        if len(line) + 1 <= leftover:
            kept_wake.append(line)
            leftover -= len(line) + 1

    parts: list[str] = []
    if preamble and len(preamble[0]) + 2 <= leftover:
        parts.append(preamble[0])
    parts.append("\n".join([wake_head, *kept_wake]))
    parts.append("\n".join([note_head, *kept_priority, *kept_other_notes]))
    out = "\n\n".join(parts) + notice
    return out if len(out) <= limit else out[: max(1, limit - len(notice))] + notice


LOOP_CONTEXT_BUDGET = 20000


def _fit_loop_context(
    *,
    ledger: str = "",
    orders: str = "",
    inbox: str = "",
    notes: str = "",
    questions: str = "",
    patterns: str = "",
    sparks: str = "",
    side: str = "",
    journal: str = "",
    budget: int = LOOP_CONTEXT_BUDGET,
    today: date | None = None,
) -> dict[str, str]:
    """控制单轮 Loop 注入上下文总字符预算，同时保住跨源并排摘要、生效规则与待复验规律的主体配额。"""
    clippers = {
        "side": _clip_side,
        "journal": lambda t, n: _clip_lines(t, n, from_tail=True),
        "questions": _clip_questions,
        "patterns": lambda t, n: watch_patterns.clip_patterns_for_context(t, n, today),
        "sparks": lambda t, n: _clip_lines(t, n, from_tail=False),
        "orders": _clip_orders,
        "inbox": lambda t, n: _clip_lines(t, n, from_tail=True),
        "notes": lambda t, n: _clip_lines(t, n, from_tail=True),
        "ledger": lambda t, n: _clip_lines(t, n, from_tail=False),
    }
    raw = {
        "ledger": ledger.strip(),
        "orders": orders.strip(),
        "inbox": inbox.strip(),
        "notes": notes.strip(),
        "questions": questions.strip(),
        "patterns": patterns.strip(),
        "sparks": sparks.strip(),
        "side": side.strip(),
        "journal": journal.strip(),
    }
    initial_caps = {
        "side": 8500,
        "orders": 6500,
        "questions": 5500,
        "patterns": 2500,
        "sparks": 6000,
        "journal": 3500,
        "inbox": 5000,
        "notes": 2500,
        "ledger": 3500,
    }
    # 两轮协同压缩：先匀出 orders/questions/journal/patterns 冗余，保住 side 至少 5500 字符的跨源事件空间
    shrink_order = (
        ("orders", 4500),
        ("questions", 3500),
        ("patterns", 1800),
        ("sparks", 3500),
        ("journal", 2200),
        ("side", 5500),
        ("inbox", 2500),
        ("notes", 1500),
        ("ledger", 2000),
        ("orders", 3500),
        ("questions", 2500),
        ("patterns", 1200),
        ("sparks", 2000),
        ("journal", 1500),
        ("side", 3500),
        ("inbox", 1500),
        ("notes", 1000),
        ("ledger", 1500),
    )
    fitted = {
        key: (clippers[key](text, initial_caps[key]) if text else "")
        for key, text in raw.items()
    }
    total = sum(len(v) for v in fitted.values())
    if total <= budget:
        return fitted
    for key, floor in shrink_order:
        if total <= budget:
            break
        cur = fitted[key]
        if len(cur) <= floor:
            continue
        excess = total - budget
        target = max(floor, len(cur) - excess)
        updated = clippers[key](raw[key], target)
        total -= len(cur) - len(updated)
        fitted[key] = updated
    return fitted

def _format_usage(stat: ModelStats) -> str:
    model = stat.model.replace("｜", "|").replace("\n", " ").strip() or "default"
    if stat.reported_calls == 0:
        return f"{model}｜{stat.calls} 次｜用量未知"
    if stat.cache_reported_calls == 0:
        return f"{model}｜{stat.calls} 次｜输入 {stat.input_tokens}｜输出 {stat.output_tokens}"
    hit = f"命中 {stat.hit_tokens}" if stat.hit_input_tokens == stat.input_tokens else f"命中 {stat.hit_tokens}/{stat.hit_input_tokens}"
    return f"{model}｜{stat.calls} 次｜输入 {stat.input_tokens}（{hit}）｜输出 {stat.output_tokens}"


# 两版文本之间增删的行；只看非空行，顺序按新增在前。
def _changed(before: str, after: str) -> list[tuple[str, str]]:
    old, new = [line.strip() for line in before.splitlines() if line.strip()], [line.strip() for line in after.splitlines() if line.strip()]
    return [("+", line) for line in new if line not in old][:20] + [("-", line) for line in old if line not in new][:20]


# 到点查看是主 Agent 自己约的，编号以 t 开头；外部事件以 e 开头。
def _timed(verdict: Verdict) -> bool:
    return verdict.event.id[0] == "t"


def _note(root: Path, now: datetime, text: str) -> None:
    (root / "log").mkdir(parents=True, exist_ok=True)
    with (root / "log" / f"{now:%Y-%m-%d}.md").open("a", encoding="utf-8") as file:
        file.write(f"- {now:%H:%M} {text}\n")


def _inbox(root: Path, now: datetime, verdicts: Sequence[Verdict], note: str = "") -> None:
    if not verdicts:
        return
    with questions.WATCH_IO_LOCK:
        root.mkdir(parents=True, exist_ok=True)
        path = root / "inbox.md"
        lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
        for verdict in verdicts:
            event = verdict.event
            reason = "；".join(part for part in (note, verdict.why) if part)
            # 到点项不在原始事件日志里，交接失败时需让待看回合读到完整条件。
            summary = " ".join(event.title.split()) if _timed(verdict) else clip(event.title or event.text, 120)
            rendered = (
                f"- [{now:%Y-%m-%d %H:%M}] #{event.id} [{event.source}] {summary}"
                + (f" {event.url}" if event.url else "")
                + (f"｜{reason}" if reason else "")
                + (f"｜{questions.OPAQUE}" if not event.url and questions.opaque(event.text or event.title) else "")
            )
            marker = f"] #{event.id} "
            replaced = False
            for idx, existing in enumerate(lines):
                if marker in existing:
                    lines[idx] = rendered
                    replaced = True
                    break
            if not replaced:
                lines.append(rendered)
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")


_INBOX_DATE_RE = re.compile(r"^- \[(\d{4}-\d{2}-\d{2})(?: (\d{2}:\d{2}))?\]")
_INBOX_CHECKBOX_RE = re.compile(r"^- \[[ xX]\]\s*")
_INBOX_EVENT_ID_RE = re.compile(r"(?:^|\s)#(\w+)\b")


def _normalize_added_inbox(path: Path, before: str, now: datetime) -> bool:
    """规范 meta 等非标准写入的 inbox 新增行：补全标准入队时间戳并按事件 ID 去重。"""
    with questions.WATCH_IO_LOCK:
        if not path.is_file():
            return False
        after = path.read_text(encoding="utf-8")
        if after == before:
            return False
        before_set = {line.strip() for line in before.splitlines() if line.strip()}
        stamp = f"- [{now:%Y-%m-%d %H:%M}]"
        out: list[str] = []
        seen_ids: dict[str, int] = {}
        changed = False

        for raw in after.splitlines():
            line = raw
            if raw.strip() and raw.strip() not in before_set and raw.lstrip().startswith("- "):
                stripped = raw.lstrip()
                if not re.match(r"^- \[\d{4}-\d{2}-\d{2} \d{2}:\d{2}\]", stripped):
                    body = _INBOX_CHECKBOX_RE.sub("", stripped)
                    if body == stripped:
                        body = stripped[2:].strip()
                    body = re.sub(r"^\[?\d{4}-\d{2}-\d{2}(?:\s+\d{2}:\d{2})?\]?\s*", "", body).strip()
                    line = f"{stamp} {body}" if body else stripped
                    changed = True
            m_id = _INBOX_EVENT_ID_RE.search(line)
            if m_id is not None:
                eid = m_id.group(1)
                if eid in seen_ids:
                    out[seen_ids[eid]] = line
                    changed = True
                    continue
                seen_ids[eid] = len(out)
            out.append(line)

        if changed:
            path.write_text("\n".join(out) + ("\n" if out else ""), encoding="utf-8")
        return changed


# 上次待看消化之后新进待看列表的条数。
def _fresh(path: Path, since: datetime | None) -> int:
    if not path.exists():
        return 0
    floor = f"{since:%Y-%m-%d %H:%M}" if since else ""
    count = 0
    for line in path.read_text(encoding="utf-8").splitlines():
        match = _INBOX_DATE_RE.match(line)
        if match is None:
            continue
        stamp = f"{match.group(1)} {match.group(2) or '23:59'}"
        if not floor or stamp > floor or (questions._RETURNED in line and stamp >= floor):
            count += 1
    return count


def _tail(path: Path, count: int) -> str:
    if not path.exists():
        return ""
    return "\n".join([line for line in path.read_text(encoding="utf-8").splitlines() if line.startswith("- ")][-count:])


# 便签是自由格式：非空且不是标题的行都算。
def count_notes(path: Path) -> int:
    if not path.exists():
        return 0
    return sum(1 for line in path.read_text(encoding="utf-8").splitlines() if line.strip() and not line.startswith("#"))


# 文件里以 "- " 开头的条目数。
def count_items(path: Path) -> int:
    return len(_tail(path, 100000).splitlines()) if path.exists() else 0


# 待看列表里带日期的行过期就删：主 Agent 几天没看的东西不再占它的注意力。
def _prune_dated(path: Path, now: datetime, days: int) -> None:
    with questions.WATCH_IO_LOCK:
        if not path.exists():
            return
        floor = f"{now - timedelta(days=days):%Y-%m-%d %H:%M}"
        lines = path.read_text(encoding="utf-8").splitlines()
        kept: list[str] = []
        for line in lines:
            match = _INBOX_DATE_RE.match(line)
            if match is not None:
                stamp = f"{match.group(1)} {match.group(2) or '00:00'}"
                if stamp < floor:
                    continue
            kept.append(line)
        if len(kept) != len(lines):
            path.write_text("\n".join(kept) + ("\n" if kept else ""), encoding="utf-8")


def _prune_logs(root: Path, now: datetime, days: int) -> None:
    floor = f"{now - timedelta(days=days):%Y-%m-%d}"
    for path in (root / "log").glob("*.md") if (root / "log").exists() else ():
        if path.stem < floor:
            path.unlink()

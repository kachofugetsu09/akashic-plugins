"""Durable, one-shot Herdr watches. Only protocol snapshots advance a watch."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import tempfile
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Literal, NamedTuple
from uuid import uuid4

from plugins.jobs.contract import JobNotices, JobOutcome, JobStatus, JobWatch


def now_ms() -> int:
    return time.time_ns() // 1_000_000


def prompt_digest(text: str) -> str:
    return hashlib.sha256(text.strip().encode()).hexdigest()


class ChatCursor(NamedTuple):
    source: str
    offset: int
    stamp: str


@dataclass
class AgentWatch:
    watch_id: str
    job_id: str
    session_id: str
    machine_id: str
    pane_id: str
    agent: str
    agent_name: str
    label: str
    started_at_ms: int
    updated_at_ms: int
    baseline_seq: int | None
    baseline_terminal_id: str
    baseline_status: str
    chat_offset: int | None
    done_file: str
    done_file_existed: bool
    done_file_mtime_ms: int | None
    settle_seconds: float = 3.0
    seen_working: bool = False
    seen_seq_advance: bool = False
    waiting_for_done_file: bool = False
    pending_status: str | None = None
    pending_since_ms: int | None = None
    state: Literal["watching", "settled", "delivered", "cancelled"] = "watching"
    outcome_status: JobStatus | None = None
    outcome_detail: str = ""
    answered_question_id: str = ""
    answering: bool = False
    following: bool = False
    chat_source: str = ""
    chat_end: int | None = None
    chat_stamp: str = ""
    first_prompt: str = ""

    def observe(
        self, pane: dict[str, Any] | None, mtime: int | None, sampled_at: int, *, blocker_question: str = ""
    ) -> JobOutcome | None:
        ready = not self.done_file or (mtime is not None and mtime != self.done_file_mtime_ms)
        if not pane or pane.get("exited") or pane.get("agent_status") == "exited":
            reason = "pane exited" if pane else "pane disappeared"
            if not ready:
                reason += f" · done_file not created or updated: {self.done_file}"
            return JobOutcome("failed", reason)
        terminal = pane.get("terminal_id")
        if terminal and self.baseline_terminal_id and terminal != self.baseline_terminal_id:
            return JobOutcome("failed", "pane instance replaced")
        seq = pane.get("state_change_seq")
        if type(seq) is int and self.baseline_seq is not None:
            if seq < self.baseline_seq:
                return JobOutcome("failed", "pane state_change_seq regressed / restarted")
            self.seen_seq_advance |= seq > self.baseline_seq

        status = pane.get("agent_status")
        self.seen_working |= status == "working"
        evidence = self.seen_working or self.seen_seq_advance or self.baseline_status in ("working", "blocked")
        # 单次 done → idle 可能只是用户看过了旧回复。旁听者要等到下一轮工作或完整的两次状态切换。
        if self.following and self.baseline_status in ("idle", "done"):
            evidence = self.seen_working or (
                type(seq) is int and self.baseline_seq is not None and seq >= self.baseline_seq + 2
            )
        idle = status in ("idle", "done") and not pane.get("launch_pending")
        self.waiting_for_done_file = idle and not ready
        if idle and ready and (evidence or self.done_file):
            if self.pending_since_ms is None:
                self.pending_since_ms = sampled_at
                self.pending_status = status
            if not self.settle_seconds or sampled_at - self.pending_since_ms >= self.settle_seconds * 1000:
                return JobOutcome("completed", f"{self.agent} · {status}")
        else:
            self.pending_since_ms = self.pending_status = None
        if status == "blocked":
            question_id = pane.get("question_id")
            changed = self.answered_question_id and question_id and question_id != self.answered_question_id
            # Agy 打开 Write-in 输入框也会推进序号。仍在原题时，不能把编辑过程当成下一道题。
            if self.answering and self.agent == "agy" and question_id and question_id == self.answered_question_id:
                return None
            if not self.answering or self.seen_seq_advance or changed:
                detail = (
                    f"waiting_for_input: {blocker_question} — 用 herdr_read 查看当前问题和指纹，再用 herdr_answer 回答"
                    if blocker_question
                    else "waiting_for_input: 用 herdr_read 查看当前问题和指纹，再用 herdr_answer 回答"
                )
                return JobOutcome("completed", detail)
        else:
            self.answering = False
        return None


class WatchManager:
    def __init__(self, root: Path, wake: Callable[[str], None]) -> None:
        self.path = root / "watches.json"
        self.wake = wake
        self.records: dict[str, AgentWatch] = {}
        self._events: dict[str, asyncio.Event] = {}
        self._jobs: JobNotices | None = None
        if self.path.exists():
            for row in json.loads(self.path.read_text(encoding="utf-8")):
                w = AgentWatch(**row)
                self.records[w.watch_id] = w

    def _save(self) -> None:
        history = sorted(
            (w for w in self.records.values() if w.state in ("delivered", "cancelled")), key=lambda w: w.updated_at_ms
        )
        for i, w in enumerate(history):
            if i < len(history) - 50 or w.updated_at_ms < now_ms() - 86_400_000:
                del self.records[w.watch_id]
                if event := self._events.pop(w.job_id, None):
                    event.set()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path: str | None = None
        try:
            with tempfile.NamedTemporaryFile(dir=self.path.parent, mode="w", encoding="utf-8", delete=False) as f:
                tmp_path = f.name
                json.dump([asdict(w) for w in self.records.values()], f, ensure_ascii=False)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, self.path)
            tmp_path = None
        finally:
            if tmp_path is not None:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    def bind(self, jobs: JobNotices | None) -> None:
        if jobs is not self._jobs:
            for event in self._events.values():
                event.set()
            self._events.clear()
            self._jobs = jobs
        self.restore()

    def restore(self) -> None:
        for w in self.records.values():
            if w.state in ("watching", "settled"):
                self._register(w)

    def _register(self, w: AgentWatch) -> None:
        if self._jobs is None or w.job_id in self._events:
            return
        event = asyncio.Event()
        self._events[w.job_id] = event

        async def settled() -> JobOutcome | None:
            if w.state == "watching":
                await event.wait()
            if self._events.get(w.job_id) is event and w.state == "settled" and w.outcome_status:
                return JobOutcome(w.outcome_status, w.outcome_detail)
            return None

        async def acknowledged() -> None:
            if w.state == "settled":
                self._finish(w, "delivered")

        async def stop() -> bool:
            return self.cancel(w)

        target = f"machine_id={w.machine_id!r}, pane_id={w.pane_id!r}"
        hint = (
            f"本次结果用 herdr_read({target}, watch_id={w.watch_id!r})。"
            "同时等多人时只领取已通知的结果，其他成员会分别回调。"
            f"等输入或无记录时用 herdr_read({target}) 看现场，再用 herdr_answer({target}, option=…, expected_fingerprint=…)。"
            '停止通知只取消监听。中断现场用 herdr_answer(keys=["ctrl+c"]) 并指定同一窗格。'
        )
        try:
            self._jobs.watch(
                JobWatch(
                    session_id=w.session_id,
                    source="conversation",
                    job_id=w.job_id,
                    kind="herdr",
                    label=w.label,
                    collect_hint=hint,
                    started_at_ms=w.started_at_ms,
                    settled=settled,
                    acknowledged=acknowledged,
                    stop=stop,
                )
            )
        except Exception:
            self._events.pop(w.job_id)
            raise

    def _changed(self, w: AgentWatch) -> None:
        w.updated_at_ms = now_ms()
        self._save()
        if w.state != "watching" and (event := self._events.get(w.job_id)):
            event.set()

    def _finish(self, w: AgentWatch, state: Literal["delivered", "cancelled"]) -> None:
        previous = w.state
        w.state = state
        try:
            self._changed(w)
        except OSError:
            w.state = previous
            raise

    def cancel(self, w: AgentWatch) -> bool:
        if w.state != "watching":
            return False
        self._finish(w, "cancelled")
        return True

    def fail_startup(self, machine: str, pane: str, reason: str) -> None:
        """外部审批后的后台补发失败时，唤醒原委托方，不改变旁听者的监听。"""
        for w in self.records.values():
            if w.state == "watching" and not w.following and (w.machine_id, w.pane_id) == (machine, pane):
                w.state = "settled"
                w.outcome_status = "failed"
                w.outcome_detail = f"首条指令未确认送达，请核对现场后再派发。{reason}"
                try:
                    self._changed(w)
                except OSError:
                    w.state, w.outcome_status, w.outcome_detail = "watching", None, ""
                    raise

    def active(self, machine: str, pane: str = "", *, session_id: str | None = None) -> AgentWatch | None:
        return next(
            (
                w
                for w in self.records.values()
                if w.state == "watching" and w.machine_id == machine and (not pane or w.pane_id == pane)
                and (session_id is None or w.session_id == session_id)
            ),
            None,
        )

    def continuing(self, session: str, pane: dict[str, Any], done_file: str) -> AgentWatch | None:
        """给当前任务补充消息时复用原监听，包括起点、稳定时间和完成文件基线。"""
        watch = self.active(pane["machine_id"], pane["pane_id"], session_id=session)
        if watch:
            if (
                (watch.baseline_terminal_id and watch.baseline_terminal_id != pane["terminal_id"])
                or (watch.agent_name and watch.agent_name != pane["agent_name"]) or watch.agent != pane["agent"]
            ):
                raise ValueError("目标已变化，请先核对原监听和窗格")
            if done_file and done_file != watch.done_file:
                raise ValueError("已有监听的 done_file 不同，未发送。省略 done_file 可沿用原监听")
        return watch

    def start(
        self,
        session_id: str,
        pane: dict[str, Any],
        *,
        done_file: str = "",
        mtime: int | None = None,
        settle_seconds: float = 3,
        cursor: ChatCursor | None = None,
        prompt: str = "",
        answering: bool = False,
        following: bool = False,
    ) -> AgentWatch | None:
        if self._jobs is None or not session_id:
            return None
        wid = uuid4().hex
        now = now_ms()
        agent = pane.get("agent") or "Herdr"
        w = AgentWatch(
            watch_id=wid,
            job_id=f"herdr-{wid}",
            session_id=session_id,
            started_at_ms=now,
            updated_at_ms=now,
            machine_id=pane["machine_id"],
            pane_id=pane["pane_id"],
            agent=agent,
            agent_name=pane.get("agent_name", ""),
            label=f"{agent} · {pane.get('title') or pane['pane_id']}"[:90],
            baseline_seq=pane.get("state_change_seq"),
            baseline_terminal_id=pane.get("terminal_id", ""),
            baseline_status=pane.get("agent_status", "unknown"),
            chat_offset=cursor.offset if cursor else (0 if prompt else None),
            chat_source=cursor.source if cursor else "",
            first_prompt=prompt_digest(prompt) if prompt and not cursor else "",
            done_file=done_file,
            done_file_existed=mtime is not None,
            done_file_mtime_ms=mtime,
            settle_seconds=max(0, min(60, settle_seconds)),
            following=following,
            answered_question_id=pane.get("question_id", "") if answering else "",
            answering=answering and pane.get("agent_status") == "blocked",
        )
        previous = self.active(w.machine_id, w.pane_id, session_id=session_id)
        self.records[wid] = w
        try:
            self._register(w)
            if previous:
                self.cancel(previous)  # single synchronous save includes the replacement
            else:
                self._save()
        except Exception:
            del self.records[wid]
            w.state = "cancelled"
            if event := self._events.pop(w.job_id, None):
                event.set()
            raise
        self.wake(w.machine_id)
        return w

    def interval(self, machine: str, default: float) -> float:
        now = now_ms()
        for w in self.records.values():
            if w.machine_id == machine and w.state == "watching" and w.pending_since_ms is not None:
                default = min(default, max(0.01, w.settle_seconds - (now - w.pending_since_ms) / 1000))
        return default

    def targets(self, machine: str) -> dict[str, str]:
        """Freeze membership before I/O. A late snapshot cannot settle a newly registered watch."""
        return {
            w.watch_id: w.done_file for w in self.records.values() if w.machine_id == machine and w.state == "watching"
        }

    def on_snapshot(
        self,
        machine: str,
        snap: dict[str, Any],
        mtimes: dict[str, int | None] | None = None,
        *,
        sampled_at: int | None = None,
        blockers: dict[str, str] | None = None,
        cursors: dict[str, ChatCursor | None] | None = None,
        queued: set[str] | None = None,
    ) -> None:
        if mtimes is None:
            mtimes = dict.fromkeys(self.targets(machine))
        if sampled_at is None:
            sampled_at = now_ms()
        if not snap.get("online") or not mtimes:
            return
        panes = {p["pane_id"]: p for project in snap["projects"] for p in project["sessions"]}
        for wid, mtime in mtimes.items():
            w = self.records.get(wid)
            if not w or w.machine_id != machine or w.state != "watching":
                continue
            pane = panes.get(w.pane_id)
            if pane and queued and pane["id"] in queued and not pane["exited"] and pane["agent_status"] != "blocked":
                continue  # 初始化期间的 working 和 idle 都不属于首条指令。
            before = vars(w).copy()
            blocker_q = (blockers or {}).get(w.pane_id, "")
            outcome = w.observe(pane, mtime, sampled_at, blocker_question=blocker_q)
            if outcome:
                w.state = "settled"
                w.outcome_status = outcome.status
                w.outcome_detail = outcome.detail
                end = (cursors or {}).get(w.pane_id)
                if (
                    outcome.status == "completed" and end and w.chat_offset is not None
                    and end.offset >= w.chat_offset and (w.chat_source == end.source or (not w.chat_source and w.chat_offset == 0))
                ):
                    w.chat_source, w.chat_end, w.chat_stamp = end
            if before != vars(w):
                try:
                    self._changed(w)
                except OSError:
                    vars(w).update(before)
                    raise
                if w.pending_since_ms is not None:
                    self.wake(machine)

"""Direct Herdr tools for Akashic sessions."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal, Protocol, runtime_checkable

from agent.plugin_composition import Context
from pydantic import BaseModel, ConfigDict, Field, StrictInt, ValidationError

from plugins.jobs.contract import JOB_NOTICES
from plugins.ledger.contract import ContentPart
from plugins.tools.contract import TOOLS, CallSource, Result

from .adapters import normalize_permission_mode
from .blocked import strip_ansi
from .delivery import BusyMode
from .protocol import HerdrError, pane_mention
from .service import HerdrService
from .watches import AgentWatch, ChatCursor


class Args(BaseModel):
    model_config = ConfigDict(extra="forbid")
    machine_id: str = "local"


class Configure(Args):
    pane_id: str
    agent_kind: Literal["codex", "agy"]
    model: str = Field(default="", description="herdr_models 返回的模型 ID。Agy 直接选对应强度的 ID。")
    effort: str = Field(default="", description="Codex 推理强度。单独指定时沿用可确认的当前模型。")
    speed: Literal["", "default", "fast", "ultrafast"] = Field(default="", description="仅 Codex。单独调整，快速档消耗更多额度。")
    allow_restart: bool = Field(default=False, description="Agy 换模型或 Codex 切速会重启并续接原会话。仅明确允许时设置。")


class Models(Args):
    agent_kind: Literal["codex", "agy", "claude", "opencode"]
    query: str = Field(default="", description="可按模型名称或 ID 筛选，例如 Hydrogen。")
    refresh: bool = Field(default=False, description="向目标机器的 CLI 重新查询，跳过插件目录缓存。")


class ListArgs(Args):
    machine_id: str = ""
    refresh: bool = False
    status: Literal["", "working", "blocked", "idle", "done", "exited", "unknown"] = ""
    query: str = Field(default="", description="按工作区、目录、分支、窗格、标题或 Agent 名称检索。")
    watching_only: bool = Field(default=False, description="仅列本会话正在等回调的 Agent。")
    preview: bool = Field(default=False, description="按需读取最近任务和进展片段，最多 12 个匹配的 Agent。默认不读对话。")


class Action(Args):
    done_file: str = Field(
        "", description="目标机器（含 SSH）上的绝对路径。要求 Agent 最后创建或更新此文件才通知完成。"
    )
    settle_seconds: float = Field(3.0, ge=0, le=60, description="空闲持续秒数，期满复查状态。")


class Spawn(Action):
    notify: bool = Field(True, description="完成或等待输入时唤醒本会话。本会话同一窗格只保留最新监听。")
    cwd: str = Field("", description="新项目目录，或已有 workspace 内的工作目录。")
    workspace_id: str = ""
    worktree_branch: str = Field("", description="从已有 workspace 创建新 worktree 的分支名。")
    agent_kind: Literal["codex", "agy", "claude", "opencode"] = "codex"
    model: str = ""
    effort: str = Field("", description="推理强度。persistent 仅适用于目标机目录明确支持的 Codex 模型。")
    speed: Literal["", "default", "fast", "ultrafast"] = Field(
        "", description="Codex 留空继承配置，default 用标准速度。加速消耗更多额度，需要指定支持该档的 model。"
    )
    permission: str = Field("", description="留空用原生默认。仅明确授权时用 bypass（YOLO，Codex/Agy/Claude）。")
    title: str = ""
    prompt: str = ""


class Send(Action):
    notify: bool = Field(True, description="完成或等待输入时唤醒本会话。运行中沿用原监听，false 不取消已有监听。")
    pane_id: str
    text: str
    when_busy: BusyMode = Field("reject", description="工作中默认拒绝。steer 补充当前任务，queue 排入下一轮。空闲时直接发送。")


class Follow(Action):
    pane_id: str
    stop_watch_id: str = Field("", description="仅取消本会话指定的监听，不向窗格发送按键。")


class Read(Args):
    pane_id: str
    watch_id: str = Field("", description="收到回调后，按该通知的 watch_id 领取本次结果。多人分别回调，不提前取其他人的结果。与 offset、screen 互斥。")
    mode: Literal["chat", "screen"] = "chat"
    offset: int = Field(0, ge=0, description="0 读最新消息，正数从上次 next_offset 增量读取。")
    limit: int = Field(40, ge=1, le=200)
    lines: int = Field(80, ge=10, le=400)
    max_chars: int = Field(8000, ge=500, le=24000)
    include_tool_results: bool = Field(
        default=False, description="核实委托时按需附带工具输出摘录，每条最多 1200 字，计入 max_chars。默认仅展示摘要和执行状态。",
    )


class Answer(Action):
    pane_id: str
    option: int | None = Field(None, ge=1)
    options: list[StrictInt] | None = Field(None, description="多选题最终勾选的普通编号，必须附题目指纹。Agy 可同时用 text 自填。")
    text: str | None = None
    cancel: bool = False
    expected_fingerprint: str = Field("", description="传入 approval.fingerprint，防止回答已经变化的问题。")
    keys: list[str] | None = Field(None, description='原始按键，例如 ["ctrl+c"] 中断现场。不可与回答混用。')
    notify: bool | None = Field(None, description="回答默认继续监听，取消或按键默认不监听。")


class Close(Args):
    pane_ids: list[str] = Field(min_length=1, max_length=50, description="要关闭的 pane_id 或 @herdr 提及列表。")
    force: bool = Field(
        default=False,
        description="是否强制关闭正在工作、等待输入、被监听或带活跃后台子进程的窗格。默认跳过以防误杀。",
    )


@runtime_checkable
class PaneTarget(Protocol):
    machine_id: str
    pane_id: str


def _validate(a: Args) -> None:
    a.machine_id = a.machine_id.strip()
    if isinstance(a, Configure):
        a.pane_id, a.model, a.effort = a.pane_id.strip(), a.model.strip(), a.effort.strip().lower()
        if not a.pane_id or not (a.model or a.effort or a.speed):
            raise ValueError("请指定 pane_id 和要调整的设置")
        if a.agent_kind == "agy" and (a.speed or a.effort):
            raise ValueError("Agy 请从 herdr_models 选择对应档位的 model")
        if a.speed and (a.model or a.effort):
            raise ValueError("切换速度需要续接，请和模型、推理强度分开操作")
        if (a.speed or a.agent_kind == "agy") and not a.allow_restart:
            raise ValueError("此操作将重启 CLI 并续接原会话，经允许后传 allow_restart=true")
    if not isinstance(a, ListArgs) and not a.machine_id:
        raise ValueError("请指定 machine_id，如 local")
    if isinstance(a, PaneTarget):
        if not a.pane_id:
            raise ValueError("请用 herdr_list 查找 pane_id")
    if isinstance(a, Read) and a.watch_id and (a.offset or a.mode != "chat"):
        raise ValueError("watch_id 只能单独读取本次结果，不能同时指定 offset 或 screen")
    if isinstance(a, Spawn):
        if not (a.cwd.strip() or a.workspace_id.strip()):
            raise ValueError("请提供 cwd 或已有的 workspace_id")
        if a.worktree_branch.strip() and not a.workspace_id.strip():
            raise ValueError("创建 worktree 需要 workspace_id")
        a.permission = normalize_permission_mode(a.agent_kind, a.permission, strict=True)
    if isinstance(a, Follow):
        if a.stop_watch_id and (not a.stop_watch_id.strip() or a.done_file):
            raise ValueError("取消监听需提供有效的 stop_watch_id，不能同时指定 done_file")
        if a.done_file and not Path(a.done_file).is_absolute():
            raise ValueError("done_file 需要目标机器上的绝对路径")
    if isinstance(a, Send) and not a.text.strip():
        raise ValueError("发送内容不能为空")
    if isinstance(a, Answer):
        if a.options is not None and (a.option is not None or not a.expected_fingerprint):
            raise ValueError("多选请提供题目指纹，不能同时传单选")
        if a.options == [] and not a.text:
            raise ValueError("请勾选普通选项或提供自填文本")
        answer = a.option is not None or a.text is not None or a.options is not None
        if a.keys is not None:
            if not a.keys or any(not k.strip() for k in a.keys) or answer or a.cancel or a.expected_fingerprint:
                raise ValueError("keys 需为非空按键列表，不能与回答、取消或指纹混用")
        elif (not answer and not a.cancel) or (answer and a.cancel) or (a.text is not None and not a.text.strip()):
            raise ValueError("请选择 option、options、text、cancel=true 或 keys，取消不能同时回答")
        if a.notify is None:
            a.notify = not a.cancel and a.keys is None
    if isinstance(a, (Spawn, Send, Answer)) and a.done_file and (not a.notify or not Path(a.done_file).is_absolute()):
        raise ValueError("done_file 需要 notify=true 和目标机器上的绝对路径")
    if isinstance(a, Close):
        cleaned: list[str] = []
        for raw in a.pane_ids:
            item = raw.strip()
            if not item:
                continue
            if item.startswith("@herdr:"):
                parts = item.split(":", 2)
                if len(parts) != 3 or not parts[1] or not parts[2]:
                    raise ValueError("请传入完整的 @herdr 提及")
                if "machine_id" in a.model_fields_set and a.machine_id != parts[1]:
                    raise ValueError("machine_id 与提及中的机器不一致")
                a.machine_id = parts[1]
            cleaned.append(item)
        if not cleaned:
            raise ValueError("请提供至少一个有效的 pane_id")
        a.pane_ids = list(dict.fromkeys(cleaned))


def _approval(prompt: dict[str, Any]) -> dict[str, Any]:
    result = {k: prompt.get(k) for k in ("kind", "question", "options", "multi_select", "fingerprint", "dangerous")}
    if prompt.get("context"):
        result["context"] = prompt["context"][-1200:]
    return result


def _profile(source: dict[str, Any]) -> dict[str, str]:
    return {k: source[k] for k in ("model", "effort", "speed", "permission") if source.get(k)}


def _clip_chat_text(text: str, limit: int, *, first: bool) -> str:
    if len(text) <= limit:
        return text
    omitted = len(text) - limit
    if first and limit >= 120:
        marker = f"\n…[已截断 {omitted} 字]…\n"
        budget = limit - len(marker)
        if budget > 40:
            head = int(budget * 0.45)
            return text[:head] + marker + text[-(budget - head) :]
    marker = f"…[前文已截断 {omitted} 字]\n"
    if limit <= len(marker):
        return text[-limit:] if limit else ""
    keep = limit - len(marker)
    return marker + text[-keep:]


def _chat(chat: dict[str, Any], a: Read) -> dict[str, Any]:
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    left = a.max_chars
    truncated = False
    forward = bool(a.offset and not chat.get("reset"))
    items = chat.get("items", [])
    next_offset = chat["offset"]
    consumed = a.offset
    # Tail spends the budget newest first. For continuation, never advance
    # over unread records just because they shared the same physical block.
    ordered = sorted(items, key=lambda row: row.get("_end", 0)) if forward else reversed(items)
    for item in ordered:
        role = item.get("role") or item.get("kind") or "notice"
        if role == "thinking":
            continue
        tool = item.get("tool") or {}
        text = str(item.get("text") or tool.get("summary") or tool.get("name") or "").strip()
        uid = item.get("id")
        if not text or (uid and uid in seen):
            continue
        if uid:
            seen.add(uid)
        if left <= 0 or len(rows) >= a.limit:
            truncated = True
            if forward and consumed > a.offset:
                next_offset = consumed
            break
        consumed = item.get("_end", consumed)
        truncated |= bool(item.get("_oversized"))
        truncated |= len(text) > left
        summary = _clip_chat_text(text, left, first=not rows)
        row: dict[str, Any] = {"role": role, "text": summary}
        left -= len(summary)
        if role == "tool":
            row["name"] = tool.get("name")
            row["done"] = bool(tool.get("done"))
            if row["done"]:
                row["failed"] = bool(tool.get("is_error"))
            if type(tool.get("exit_code")) is int:
                row["exit_code"] = tool["exit_code"]
            if a.include_tool_results and tool.get("result"):
                output = strip_ansi(str(tool["result"])).strip()
                budget = min(1200, left)
                row["result"] = _clip_chat_text(output, budget, first=True)
                row["result_truncated"] = len(output) > budget or bool(item.get("_oversized"))
                truncated |= row["result_truncated"]
                left -= len(row["result"])
        rows.append(row)
    if chat.get("has_older") and len(rows) >= a.limit:
        truncated = True
    return {
        "items": rows if forward else rows[::-1],
        "next_offset": next_offset,
        "has_older": bool(chat.get("has_older") or truncated),
        "truncated": truncated,
    }


class HerdrTool:
    def __init__(self, ctx: Context, service: HerdrService, schema: type[Args]) -> None:
        self.ctx = ctx
        self.service = service
        self.schema = schema
        self.idempotent = schema in (ListArgs, Read, Models)

    def _parse(self, arguments: Mapping[str, object]) -> Args:
        """用已声明的参数模式识别窗格地址，准备与执行阶段都核对机器。"""
        a = self.schema.model_validate(arguments)
        if not isinstance(a, PaneTarget):
            return a
        a.pane_id = a.pane_id.strip()
        if a.pane_id.startswith("@herdr:"):
            target = a.pane_id.split(":", 2)
            if len(target) != 3 or not target[1] or not target[2]:
                raise ValueError("请传入完整的 @herdr 提及")
            if "machine_id" in a.model_fields_set and a.machine_id.strip() != target[1]:
                raise ValueError("machine_id 与提及中的机器不一致")
            a.machine_id = target[1]
        return a

    async def prepare(
        self, arguments: Mapping[str, object], source: CallSource | None = None
    ) -> Mapping[str, object] | str:
        try:
            a = self._parse(arguments)
            _validate(a)
        except ValidationError as exc:
            err = exc.errors()[0]
            field = ".".join(map(str, err["loc"]))
            if err["type"] == "extra_forbidden":
                return f"参数错误：不支持 {field}"
            if err["type"] == "missing":
                return f"参数错误：请提供 {field}"
            return f"参数错误：{field} 不符合要求（{err['msg']}）"
        except ValueError as exc:
            return f"参数错误：{exc}"
        session = source.messages[-1].session_id if source and source.messages else ""
        return {**a.model_dump(), "_session": session or ""}

    async def query(self, key: str) -> Result | None:
        return None

    async def invoke(self, key: str, arguments: Mapping[str, object]) -> Result:
        try:
            args = dict(arguments)
            session = str(args.pop("_session", ""))
            a = self._parse(args)
            if isinstance(a, PaneTarget) and not (isinstance(a, Follow) and a.stop_watch_id):
                await self._resolve_pane(a)
            _validate(a)
            data: dict[str, Any] = await self._run(a, session)
        except HerdrError as exc:
            data = {"ok": False, "error": str(exc), "code": exc.code}
            if exc.code == "startup_timeout":
                data.update(queued_prompt_sent=False, watching=False)
        except Exception as exc:  # noqa: BLE001 - map provider failures to a tool result
            data = {"ok": False, "error": str(exc) or type(exc).__name__}
        text = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        return Result("error" if data.get("error") else "success", (ContentPart("text", text),))

    async def _resolve_pane(self, target: PaneTarget) -> None:
        """所有指定窗格的调用统一核对地址。取消监听只核对原回执，不依赖在线状态。"""
        snap = await self.service.refresh_machine(target.machine_id.strip(), broadcast=False)
        if not snap["online"]:
            raise ValueError(snap["error"] or "机器离线")
        address = target.pane_id
        if not address.startswith("@herdr:"):
            return
        matches = [
            p["pane_id"] for project in snap["projects"] for p in project["sessions"]
            if pane_mention(p) == address
        ]
        if len(matches) != 1:
            raise HerdrError("stale_mention", "此提及已失效，请用 herdr_list 重新核对收件人")
        target.pane_id = matches[0]

    def _meta(self, p: dict[str, Any], session: str) -> dict[str, Any]:
        w = self.service.watches.active(p["machine_id"], p["pane_id"], session_id=session)
        status = "exited" if p.get("exited") else p["agent_status"]
        return {
            **{
                k: p.get(k) for k in ("machine_id", "pane_id", "agent", "agent_name", "state_change_seq", "terminal_id")
            },
            "status": status,
            "mention": pane_mention(p),
            "watching": bool(w),
            "watch_id": w.watch_id if w else None,
            "waiting_for_done_file": bool(w and w.waiting_for_done_file),
        }

    async def _preview(self, row: dict[str, Any]) -> None:
        """仅展示最近一轮的提问和可见进展，禁止把上一轮结论当成本轮回答。"""
        try:
            chat = await self.service.get_chat(row["machine_id"], row["pane_id"], mode="preview", limit=12)
        except (HerdrError, OSError, TimeoutError) as exc:
            row["preview_error"] = str(exc) or "读取超时"
            return
        row.update(_profile(chat["settings"]))
        for item in reversed(chat["items"]):
            role = item.get("role") or item["kind"]
            if role == "user":
                row["task"] = str(item.get("text") or "").strip()[:180]
                break
            if role not in ("assistant", "tool") or "latest" in row:
                continue
            tool = item.get("tool") or {}
            text = str(item.get("text") or tool.get("summary") or tool.get("name") or "").strip()
            if text:
                latest: dict[str, Any] = {"role": role, "text": text[:240]}
                if role == "tool":
                    latest.update(done=bool(tool.get("done")), failed=bool(tool.get("is_error")))
                row["latest"] = latest

    def _any_watching(self, machine_id: str, pane_id: str) -> bool:
        return any(
            w.state == "watching" and w.machine_id == machine_id and w.pane_id == pane_id
            for w in self.service.watches.records.values()
        )

    def _classify_cleanup(self, row: dict[str, Any], proc_info: dict[str, Any], *, any_watching: bool) -> tuple[str, str]:
        status = str(row.get("status") or "")
        cwd = str(row.get("cwd") or "")
        bg_children = list(proc_info.get("bg_children") or [])
        age_hours = proc_info.get("age_hours")
        if status == "idle" and bg_children:
            return "idle(bg)", f"bg: {', '.join(bg_children)}"
        if any_watching or row.get("watching"):
            return "", ""
        if row.get("exited"):
            return "stale", "exited"
        if cwd.endswith(" (deleted)") and status not in ("working", "blocked"):
            return "stale", "cwd deleted"
        if status == "done" and isinstance(age_hours, (int, float)) and age_hours >= 2.0 and not bg_children:
            return "stale", f"done {age_hours}h, no bg"
        if status == "idle" and isinstance(age_hours, (int, float)) and age_hours >= 6.0 and not bg_children:
            return "idle(quiet)", f"idle {age_hours}h, no bg"
        return "", ""

    async def _list(self, a: ListArgs, session: str) -> dict[str, Any]:
        machines: list[dict[str, Any]] = []
        panes: list[dict[str, Any]] = []
        cleanup_notes: list[str] = []
        query = a.query.strip().casefold()
        cfgs = [cfg for cfg in self.service.registry.list() if not a.machine_id or cfg.id == a.machine_id]
        if a.machine_id and not cfgs:
            raise ValueError(f"未知机器 {a.machine_id}，请用 herdr_list 查看机器")

        snaps = await asyncio.gather(*(self.service.machine_snapshot(cfg.id, a.refresh) for cfg in cfgs))
        stats_list = await asyncio.gather(*(
            self.service.proc_stats(cfg.id) if snap.get("online") else asyncio.sleep(0, result={})
            for cfg, snap in zip(cfgs, snaps, strict=True)
        ))

        for cfg, snap, pstats in zip(cfgs, snaps, stats_list, strict=True):
            m_row: dict[str, Any] = {k: snap.get(k) for k in ("id", "label", "transport", "online", "error")}
            proc_panes = pstats.get("panes") if isinstance(pstats.get("panes"), dict) else {}
            memory = pstats.get("memory")
            mem_info = memory if isinstance(memory, dict) else {}

            by_status: dict[str, int] = {}
            total_panes = 0
            total_rss_mb = 0.0
            total_swap_mb = 0.0
            stale_count = 0
            stale_rss_mb = 0.0
            idle_quiet_count = 0
            idle_bg_count = 0

            for project in snap["projects"]:
                for p in project["sessions"]:
                    total_panes += 1
                    row = self._meta(p, session)
                    st = str(row["status"])
                    by_status[st] = by_status.get(st, 0) + 1
                    row.update(
                        workspace=project["label"], branch=project["branch"], title=self.service.pane_title(cfg.id, p),
                        has_approval=st == "blocked",
                    )
                    row.update({k: p[k] for k in (
                        "workspace_id", "cwd", "exited", "last_active_ms", "launch_pending",
                    ) if k in p})
                    row.update(_profile(p))

                    pinfo = proc_panes.get(p["pane_id"]) if isinstance(proc_panes, dict) else None
                    if isinstance(pinfo, dict):
                        rss_mb = float(pinfo.get("rss_mb") or 0.0)
                        swap_mb = float(pinfo.get("swap_mb") or 0.0)
                        total_rss_mb += rss_mb
                        total_swap_mb += swap_mb
                        row["rss_mb"] = rss_mb
                        if swap_mb > 0:
                            row["swap_mb"] = swap_mb
                        if "age_hours" in pinfo:
                            row["age_hours"] = pinfo["age_hours"]
                        if pinfo.get("bg_children"):
                            row["bg_children"] = pinfo["bg_children"]
                    else:
                        pinfo = {}

                    hint, reason = self._classify_cleanup(
                        row, pinfo, any_watching=self._any_watching(cfg.id, p["pane_id"]),
                    )
                    if hint:
                        row["cleanup_hint"] = hint
                        row["cleanup_reason"] = reason
                        if hint == "stale":
                            stale_count += 1
                            stale_rss_mb += float(row.get("rss_mb") or 0.0)
                        elif hint == "idle(quiet)":
                            idle_quiet_count += 1
                        elif hint == "idle(bg)":
                            idle_bg_count += 1

                    if (a.status and row["status"] != a.status) or (a.watching_only and not row["watching"]):
                        continue
                    if query and not any(query in str(row[k]).casefold() for k in (
                        "pane_id", "workspace_id", "workspace", "branch", "title", "cwd", "agent", "agent_name",
                    )):
                        continue
                    panes.append(row)

            if snap.get("online"):
                resources: dict[str, Any] = {
                    "panes_total": total_panes,
                    "by_status": by_status,
                    "total_rss_gib": round(total_rss_mb / 1024, 2),
                    "total_swap_gib": round(total_swap_mb / 1024, 2),
                    "stale_count": stale_count,
                    "idle_quiet_count": idle_quiet_count,
                    "idle_bg_count": idle_bg_count,
                    **mem_info,
                }
                m_row["resources"] = resources
                avail_gib = mem_info.get("mem_avail_gib")
                if stale_count > 0 or idle_quiet_count > 0 or (isinstance(avail_gib, (int, float)) and avail_gib < 4.0):
                    parts = [f"{cfg.id} 共 {total_panes} 个窗格（占 {resources['total_rss_gib']} GiB"]
                    if isinstance(avail_gib, (int, float)):
                        parts[0] += f"，机器剩 {avail_gib} GiB"
                    parts[0] += "）"
                    if stale_count:
                        parts.append(f"可安全清理 stale {stale_count} 个（约 {round(stale_rss_mb / 1024, 2)} GiB），可用 herdr_close 收掉")
                    if idle_quiet_count:
                        parts.append(f"另有 idle(quiet) {idle_quiet_count} 个长时间空闲无后台任务，请先确认")
                    cleanup_notes.append("；".join(parts))
            machines.append(m_row)

        data: dict[str, Any] = {"machines": machines, "panes": panes}
        if cleanup_notes:
            data["cleanup_note"] = " | ".join(cleanup_notes)
        if a.preview:
            targets = [p for p in panes if p["agent"] and not p["exited"]]
            await asyncio.gather(*(self._preview(row) for row in targets[:12]))
            if len(targets) > 12:
                data["preview_note"] = "只预览前 12 位，请用 query 或 status 缩小范围"
        return data

    async def _run(self, a: Args, session: str) -> dict[str, Any]:
        if isinstance(a, Configure):
            if a.speed:
                return await self.service.restart_session(a.machine_id, a.pane_id, speed=a.speed)
            result = await self.service.set_session_model(
                a.machine_id, a.pane_id, a.model, a.effort, queue_if_busy=False, expected_agent=a.agent_kind,
            )
            return {"ok": True, "machine_id": a.machine_id, "pane_id": a.pane_id, **result}
        if isinstance(a, Models):
            catalog = await self.service.model_catalog(a.machine_id, a.agent_kind, refresh=a.refresh)
            rows = catalog["models"]
            query = a.query.strip().casefold()
            assert isinstance(rows, list)
            data: dict[str, Any] = {
                "machine_id": a.machine_id, "agent_kind": a.agent_kind, "state": catalog["state"],
                "models": [m for m in rows if query in f"{m['id']} {m['label']}".casefold()],
            }
            if a.agent_kind == "claude" and rows:
                data["note"] = "Claude Code 返回常见模型别名，不能据此确认账户可用性。"
            return data
        if isinstance(a, ListArgs):
            return await self._list(a, session)
        if isinstance(a, Close):
            return await self._close(a)
        machine = a.machine_id
        if isinstance(a, Follow) and a.stop_watch_id:
            # 离线、退出和窗格已关闭时也可以取消。旧回执不能取消新任务。
            w = self.service.watches.records.get(a.stop_watch_id)
            if w and w.machine_id == machine and w.session_id == session and a.pane_id in (
                w.pane_id, pane_mention({
                    "machine_id": machine, "pane_id": w.pane_id, "agent": w.agent,
                    "terminal_id": w.baseline_terminal_id, "agent_name": w.agent_name,
                })
            ) and self.service.watches.cancel(w):
                return {"ok": True, "watching": False, "watch_id": w.watch_id}
            raise ValueError("本会话没有该活动监听，请用 herdr_list 确认 watch_id")
        pane: dict[str, Any] = {}
        if isinstance(a, (Read, Send, Answer, Follow)):
            pane = self.service.pane_meta(machine, a.pane_id) or {}
            if not pane or (pane.get("exited") and not isinstance(a, Read)):
                fleet = await self._list(ListArgs(), session)
                suggestions = [
                    f"{p['machine_id']}/{p['pane_id']} · {p['title']}" for p in fleet["panes"] if not p["exited"]
                ]
                return {"ok": False, "error": f"未找到活动窗格 {machine}/{a.pane_id}", "suggestions": suggestions[:8]}
            if isinstance(a, Read):
                return await self._read(a, pane, session)
            if isinstance(a, Follow):
                return await self._follow(a, pane, session)
            if isinstance(a, Send) and pane["agent_status"] == "blocked":
                return {
                    "ok": False,
                    "error": "当前等待输入，请用 herdr_read 查看并用 herdr_answer 回答",
                    **self._meta(pane, session),
                    "approval": await self._visible(machine, a.pane_id),
                }
        assert isinstance(a, (Spawn, Send, Answer))
        return await self._act(a, pane, session)

    async def _close(self, a: Close) -> dict[str, Any]:
        snap = await self.service.refresh_machine(a.machine_id, broadcast=False)
        if not snap.get("online"):
            raise ValueError(snap.get("error") or "机器离线")
        pstats = await self.service.proc_stats(a.machine_id)
        proc_panes = pstats.get("panes") if isinstance(pstats.get("panes"), dict) else {}

        by_pane: dict[str, dict[str, Any]] = {}
        by_mention: dict[str, dict[str, Any]] = {}
        for project in snap.get("projects") or []:
            for p in project.get("sessions") or []:
                by_pane[p["pane_id"]] = p
                m = pane_mention(p)
                if m:
                    by_mention[m] = p

        closed: list[str] = []
        skipped: list[dict[str, str]] = []
        errors: list[dict[str, str]] = []

        for target in a.pane_ids:
            pane = by_mention.get(target) if target.startswith("@herdr:") else by_pane.get(target)
            if not pane:
                skipped.append({"pane_id": target, "reason": "未找到窗格"})
                continue
            pid = pane["pane_id"]
            status = "exited" if pane.get("exited") else str(pane.get("agent_status") or "")
            pinfo = proc_panes.get(pid) if isinstance(proc_panes, dict) else {}
            bg_children = list(pinfo.get("bg_children") or []) if isinstance(pinfo, dict) else []
            if not a.force:
                if status in ("working", "blocked"):
                    skipped.append({"pane_id": pid, "reason": f"状态为 {status}"})
                    continue
                if self._any_watching(a.machine_id, pid):
                    skipped.append({"pane_id": pid, "reason": "有会话正在监听等待回调"})
                    continue
                if bg_children:
                    skipped.append({"pane_id": pid, "reason": f"存在活跃后台子进程: {', '.join(bg_children)}"})
                    continue
            try:
                await self.service.close_session(a.machine_id, pid, refresh=False)
                closed.append(pid)
            except Exception as exc:  # noqa: BLE001
                errors.append({"pane_id": pid, "error": str(exc) or type(exc).__name__})

        if closed:
            await self.service.refresh_machine(a.machine_id)
        return {
            "ok": not errors,
            "machine_id": a.machine_id,
            "closed": closed,
            "skipped": skipped,
            "errors": errors,
        }

    async def _follow(self, a: Follow, pane: dict[str, Any], session: str) -> dict[str, Any]:
        """在已有 Agent 上旁听一次停顿，不发消息也不抢别的会话的通知。"""
        if not session:
            raise ValueError("缺少调用会话，无法通知")
        if not pane.get("agent"):
            raise ValueError("目标窗格没有运行中的 Agent")
        if pane["agent_status"] == "blocked":
            return {**self._meta(pane, session), "approval": await self._visible(a.machine_id, a.pane_id)}
        svc = self.service
        mtime = await svc.file_mtime(a.machine_id, a.done_file) if a.done_file else None
        w = svc.watches.active(a.machine_id, a.pane_id, session_id=session)
        if w:
            if w.done_file != a.done_file or w.settle_seconds != a.settle_seconds:
                raise ValueError("本会话已有不同条件的监听，请先核对并取消原 watch_id")
        else:
            w = svc.watches.start(
                session, pane, done_file=a.done_file, mtime=mtime, settle_seconds=a.settle_seconds,
                cursor=await svc.chat_cursor(pane), following=True,
            )
        if w is None:
            raise ValueError("jobs plugin unavailable，未挂载监听")
        return {
            **self._meta(pane, session), "ok": True, "job_id": w.job_id, "chat_offset": w.chat_offset,
            "note": "只监听一次。当前任务结束、需要输入或异常退出会唤醒本会话。空闲时等下一轮，不重复通知旧结果。",
        }

    async def _visible(self, machine: str, pid: str) -> dict[str, Any]:
        try:
            return _approval(await self.service.visible_approval(machine, pid))
        except HerdrError as exc:
            return {"error": str(exc), "hint": "请用 herdr_read 重新查看"}

    async def _read(self, a: Read, p: dict[str, Any], session: str) -> dict[str, Any]:
        result = self._meta(p, session)
        if a.watch_id:
            watch = self.service.watches.records.get(a.watch_id)
            if not watch or not session or (watch.session_id, watch.machine_id, watch.pane_id) != (session, a.machine_id, a.pane_id):
                raise HerdrError("watch_not_found", "当前会话在此窗格找不到这次监听")
            if watch.state == "cancelled":
                raise HerdrError("watch_cancelled", "这次监听已取消，不会再收到它的通知。需要重新旁听时用 herdr_follow")
            if watch.state == "watching":
                raise HerdrError("watch_not_settled", "仍在等这位成员。结束本轮等它自己的回调，无需重发或轮询")
            chat = await self.service.get_chat(a.machine_id, a.pane_id, limit=a.limit, watch=watch)
            receipt: dict[str, Any] = {"watch_id": a.watch_id, "agent": watch.agent, "outcome": watch.outcome_status, **_chat(chat, a)}
            # 本次回执的内容已固定。另列当前会话仍在等谁，不带出其他任务的文本和领取凭据。
            waiting = [
                {"machine_id": w.machine_id, "pane_id": w.pane_id, "agent": w.agent}
                for w in self.service.watches.records.values()
                if w.session_id == session and w.state == "watching"
            ]
            if waiting:
                receipt.update(still_watching=waiting, note="这是本次委托的结果。其余监听会分别回调，先结束本轮等待。")
            return receipt
        result.update(_profile(p))
        if a.mode == "screen":
            screen = await self.service.read_screen(a.machine_id, a.pane_id, lines=a.lines, fmt="text")
            text = strip_ansi(screen["text"]).rstrip()
            result.update(text=text[-a.max_chars :], truncated=bool(screen.get("truncated") or len(text) > a.max_chars))
        else:
            offset = a.offset
            cursor = ""
            for _ in range(8):
                chat = await self.service.get_chat(
                    a.machine_id, a.pane_id, from_offset=offset, mode="since" if offset else "tail",
                    limit=a.limit, tool_read=True, cursor=cursor,
                )
                page = _chat(chat, a)
                if (not offset or page["items"] or chat.get("reset")
                        or not offset < chat["offset"] < chat.get("size", 0)):
                    break
                offset = chat["offset"]
                cursor = chat.get("cursor", "")
            if not page["items"] and a.offset and page["next_offset"] > a.offset:
                page["items"] = [{"role": "notice", "text": "此段没有可显示的消息"}]
            result.update(page)
            result.update(_profile(chat["settings"]))
            if chat.get("approval"):
                result["approval"] = _approval(chat["approval"])
        if result["status"] == "blocked" and "approval" not in result:
            result["approval"] = await self._visible(a.machine_id, a.pane_id)
        return result

    async def _act(self, a: Spawn | Send | Answer, p: dict[str, Any], session: str) -> dict[str, Any]:
        svc = self.service
        machine = a.machine_id
        watch: AgentWatch | None = None
        reused = False
        receipt: dict[str, Any] = {
            "ok": True,
            "machine_id": machine,
            "watching": False,
            "watch_id": None,
            "job_id": None,
        }

        notify = bool(a.notify)
        if notify:
            with self.ctx.borrow(JOB_NOTICES) as jobs:
                if jobs is None:
                    receipt["notice"] = "jobs plugin unavailable"
                    notify = False
                elif not session:
                    receipt["notice"] = "缺少调用会话，无法通知"
                    notify = False

        async def prepare_watch(pane: dict[str, Any], *, answering: bool = False) -> Callable[[], None] | None:
            """提前采样可能跨 SSH 的游标和文件时间。验证问题后只需同步注册。"""
            working = isinstance(a, Send) and pane["agent_status"] == "working" and bool(session)
            previous = svc.watches.continuing(session, pane, a.done_file) if working else None
            if not notify and not previous:
                return None
            mtime = None
            cursor = None
            queued_prompt = ""
            if not previous:
                mtime = await svc.file_mtime(machine, a.done_file) if a.done_file else None
                queued = svc._queued_prompts.get(f"{machine}/{pane['pane_id']}") if answering and not isinstance(a, Spawn) else None
                cursor = ChatCursor("", 0, "") if isinstance(a, Spawn) else await svc.chat_cursor(pane)
                if cursor is None and queued:
                    cursor = ChatCursor("", 0, "")
                    queued_prompt = queued[0]

            def register_prepared() -> None:
                nonlocal watch, reused
                # 读屏期间原监听可能已经结算，或同会话通过 follow 新增了监听。
                if working:
                    current = svc.watches.continuing(session, pane, a.done_file)
                    if previous and current is not previous:
                        raise ValueError("原监听已变化，未发送。请先核对本轮结果")
                    if current:
                        watch = current
                        reused = True
                        receipt.update(
                            watching=True, watch_id=watch.watch_id, job_id=watch.job_id,
                            note="已沿用本会话的监听和原完成条件，无需重新挂载。",
                        )
                        return
                start_watch(pane, answering, mtime, cursor, queued_prompt)

            return register_prepared

        def start_watch(
            pane: dict[str, Any],
            answering: bool,
            mtime: int | None,
            cursor: ChatCursor | None,
            queued_prompt: str = "",
        ) -> None:
            nonlocal watch
            with self.ctx.borrow(JOB_NOTICES) as jobs:
                if jobs is not None:
                    watch = svc.watches.start(
                        session,
                        pane,
                        done_file=a.done_file,
                        mtime=mtime,
                        cursor=cursor,
                        prompt=a.text if isinstance(a, Send) else queued_prompt,
                        settle_seconds=a.settle_seconds,
                        answering=answering,
                    )
            if watch:
                receipt.update(
                    watching=True,
                    watch_id=watch.watch_id,
                    job_id=watch.job_id,
                    note=(
                        "启动等待审批，请先用 herdr_answer 处理；已挂载监听，通过后会继续等待任务完成。"
                        if answering and isinstance(a, Spawn)
                        else "完成、需要输入或异常退出时分别唤醒。派发完就结束本轮，收到通知后只取对应成员的回执，无需轮询。"
                    ),
                )
            else:
                receipt["notice"] = "jobs plugin unavailable"

        async def register(pane: dict[str, Any], *, answering: bool = False) -> None:
            start = await prepare_watch(pane, answering=answering)
            if start:
                start()

        async def before_send(info: dict[str, Any]) -> None:
            assert isinstance(a, Spawn)
            await register(
                {
                    **info,
                    "title": a.title,
                    "state_change_seq": info["baseline_seq"],
                    "agent_status": info["baseline_status"],
                },
                answering=bool(info.get("blocked_on_start")),
            )

        try:
            if isinstance(a, Spawn):
                kwargs = a.model_dump(exclude={"notify", "done_file", "settle_seconds"})
                created = await svc.create_session(**kwargs, before_send=before_send if notify else None)
                receipt.update(created)
            else:
                receipt.update(pane_id=a.pane_id)
                if isinstance(a, Send):
                    p = await svc.delegate_prompt(p, a.text, prepare_watch, when_busy=a.when_busy)
                    receipt.update(
                        agent=p["agent"],
                        agent_name=p["agent_name"],
                        delivery=p["delivery"],
                        watch_reused=reused,
                        baseline_seq=p.get("state_change_seq"),
                        chat_offset=watch.chat_offset if watch else None,
                    )
                    if p.get("notice"):
                        receipt["notice"] = p["notice"]
                else:
                    if a.keys:
                        await register(p, answering=True)
                        await svc.send_keys(machine, a.pane_id, a.keys)
                    else:
                        answer = await svc.answer_blocked(
                            machine,
                            a.pane_id,
                            option=a.option,
                            options=a.options,
                            text=a.text,
                            cancel=a.cancel,
                            expected_fingerprint=a.expected_fingerprint,
                            before_answer=await prepare_watch(p, answering=True),
                        )
                        receipt.update(answer)
                        if answer.get("queued_prompt_sent") is False and watch:
                            svc.watches.cancel(watch)
                            receipt.update(watching=False, watch_id=None, job_id=None)
        except (Exception, asyncio.CancelledError):
            if watch and not reused:
                svc.watches.cancel(watch)
            raise
        pid = receipt["pane_id"]
        if isinstance(a, Answer):
            receipt["status"] = (svc.pane_meta(machine, pid) or {}).get("agent_status", "unknown")
        if receipt.get("blocked_on_start") or receipt.get("status") == "blocked":
            receipt["approval"] = await self._visible(machine, pid)
        return receipt


async def register_tools(ctx: Context, service: HerdrService) -> None:
    tools = ctx.require(TOOLS)
    await tools.declare_group(
        ctx,
        always_on=False,
        description="与外部编码 Agent（Codex/Astra、Agy、Claude Code、OpenCode）讨论、评审、委托任务、查看进展或处理审批的默认入口。提到找 Astra/Codex 等交流时直接加载使用；启动前先调 herdr_models 查目标机最新可用模型，不猜旧版本号。",
        icon="terminal",
    )

    async def add(name: str, schema: type[Args], description: str) -> None:
        tool = HerdrTool(ctx, service, schema)

        @asynccontextmanager
        async def open_tool(_options: Mapping[str, object]) -> AsyncIterator[HerdrTool]:
            yield tool

        _ = await tools.register(
            ctx,
            name=name,
            parameters=schema.model_json_schema(),
            description=description + (
                " pane_id 可直接传入 @herdr:… 提及，保留完整原文。" if "pane_id" in schema.model_fields else ""
            ),
            open=open_tool,
            idempotent=tool.idempotent,
            parallel=tool.idempotent,
        )

    await add("herdr_list", ListArgs, "查看谁在做什么。query 查项目或名字，preview=true 看任务进展，watching_only 看自己在等谁。现场状态用 refresh=true。")
    await add("herdr_spawn", Spawn, "指定 cwd 或 workspace_id 启动外部编码 Agent（Codex/Astra、Agy、Claude Code、OpenCode）开展讨论或任务。启动前先调 herdr_models 查目标机实时可用模型并优先选对应系列最新版本，不猜旧版本号。默认被动通知，启动审批见 approval。")
    await add("herdr_send", Send, "向空闲 Agent 发任务。工作中须明确用 when_busy=steer 插话或 queue 入队，仅旁听用 herdr_follow，审批用 herdr_answer。")
    await add("herdr_follow", Follow, "旁听已有 Agent 的本轮或下一轮，无需发消息。传 stop_watch_id 只取消本会话的监听。")
    await add("herdr_read", Read, "传 watch_id 收取本次委托结果。省略时可看当前模型、思考强度、速度、权限和对话或屏幕，审批时核对 approval 和 fingerprint。")
    await add("herdr_answer", Answer, "按指纹回答审批、取消或发送原始按键。回答后默认继续监听。")
    await add("herdr_models", Models, "查询目标机实时可用模型 ID、推理强度 efforts 和加速档 speeds。讨论或派发前先查此工具确认最新可用型号，不依赖记忆里的旧版本号。")
    await add("herdr_configure", Configure, "调整空闲 Codex 的模型、推理强度或速度，或续接 Agy 更换型号。只作用于指定会话，忙时不排队。")
    await add("herdr_close", Close, "关闭已结束或不再需要的 Herdr 窗格释放内存。默认跳过 working、blocked、被监听或带活跃后台子进程的窗格。")

"""Herdr 多机器编排服务：聚合拓扑、增量 Transcript 读取、审批应答与图片上传回读。"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import mimetypes
import os
import posixpath
import re
import secrets
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

from plugins.design.contract import DesignBridge
from plugins.visuals.contract import VisualRenderer

from .adapters import (
    HARNESS_CATALOG,
    agy_truncated_steps,
    build_launch_args,
    default_permission_mode,
    discover_commands,
    enrich_items_for_ui,
    extract_session_meta,
    full_tool_output,
    is_generic_pane_title,
    load_agy_full_map,
    locate_local_transcript,
    lookup_agy_native_title,
    normalize_permission_mode,
    parse_transcript_chunk,
    search_transcript_snippet,
)
from .turn_pages import Record, display_blocks, fold_rows, parse_display, prepare_detail, preview_rows, prune_completed, records, turn_page
from .blocked import (
    agy_write_in_ready,
    build_answer_steps,
    classify_visible_screen,
    detect_missed_blocker,
    has_empty_composer,
    is_startup_waiting_screen,
    multiselect_keys,
    parse_blocked_screen,
    prompt_fingerprint,
    raw_fallback_prompt,
)
from .client import LocalHerdrClient
from .codex_model import _EFFORT, switch_model
from .delivery import BusyMode, WorkingDelivery
from .machines import MachineRegistry, default_local_machine
from .mcp_bridge import (
    MANAGED_SKILL_MARKER,
    MCP_SERVER_SCRIPT,
    LocalMcpSocketServer,
    build_managed_skills,
    default_mcp_script,
    herdr_design_session_id,
    sync_local_agent_assets,
)
from .protocol import HerdrError, is_valid_image_bytes, normalize_snapshot, pane_mention
from .remote_bridge import RemoteHerdrClient
from .watches import AgentWatch, ChatCursor, WatchManager, now_ms, prompt_digest

logger = logging.getLogger(__name__)

ALLOWED_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}
MAX_UPLOAD_BYTES = 20 * 1024 * 1024
_VISUAL_ID_RE = re.compile(r"^[0-9a-f]{16}$")
_MAX_DESIGN_RESULT_CHARS = 48 * 1024
_STARTUP_TIMEOUT = 15.0
_STARTUP_POLL = 0.25


def _make_agent_name(kind: str) -> str:
    prefix = re.sub(r"[^a-z0-9]", "", kind.lower())[:10] or "agent"
    return f"{prefix}-{secrets.token_hex(3)}"


class HerdrService:
    """统一管理本机与远端多机器 Herdr 生命周期、状态缓存与 Transcript 增量读取。"""

    def __init__(self, data_root: Path, local_session: str = "default", local_socket: str = "") -> None:
        self.data_root = data_root
        self.upload_root = data_root / "uploads"
        self.visuals_root = data_root / "visuals"
        self.registry = MachineRegistry(data_root, default_local_machine(local_session, local_socket))
        self._clients: dict[str, LocalHerdrClient | RemoteHerdrClient] = {}
        self._visual_renderer: VisualRenderer | None = None
        self._design_bridge: DesignBridge | None = None
        self._local_mcp_server: LocalMcpSocketServer | None = None
        self._mcp_script_by_machine: dict[str, str] = {}
        self._mcp_sync_tasks: dict[str, asyncio.Task[None]] = {}
        self._snapshots: dict[str, dict[str, Any]] = {}
        self._refresh_locks: dict[str, asyncio.Lock] = {}
        self._dirty: set[str] = set()
        self._broadcast_requested: set[str] = set()
        self._reconcile_wake: dict[str, asyncio.Event] = {}
        self.watches = WatchManager(data_root, self._wake)
        self._watchers: dict[str, tuple[asyncio.Event, asyncio.Task[None]]] = {}
        self._subscribers: set[asyncio.Queue[dict[str, Any]]] = set()
        self._chat_tails: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._folded_pages: OrderedDict[tuple[str, str, int], list[dict[str, Any]]] = OrderedDict()
        self._pending_tools: dict[str, dict[str, dict[str, Any]]] = {}
        self._queued_prompts: dict[str, tuple[str, list[str] | None, str]] = {}
        self._transcript_cache: dict[tuple[str, str, str], str] = {}
        self._pane_transcript_cache: dict[tuple[str, str, str], tuple[float, str]] = {}
        self._pane_first_seen: dict[str, float] = {}
        self._pane_settings: dict[str, dict[str, str]] = {}
        self._agy_mode_sample: dict[str, tuple[str, float]] = {}
        self._pending_model_switches: dict[str, tuple[str, str]] = {}
        self._pending_permission_switches: dict[str, str] = {}
        self._pending_drain_tasks: dict[str, asyncio.Task[None]] = {}
        self._pr_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}
        self._ui_state: dict[str, Any] = {
            "pins": [],
            "mutes": [],
            "renames": {},
            "archived": {},
            "sleeping": {},
            "recent_dirs": {},
            "worktree_prefs": {},
        }
        self._catalog_cache: dict[tuple[str, str], tuple[float, dict[str, object]]] = {}
        self._catalog_inflight: dict[tuple[str, str], asyncio.Task[dict[str, object]]] = {}
        self._warmed_machines: set[str] = set()
        self._pane_locks: dict[str, asyncio.Lock] = {}
        self._remote_meta_cache: dict[str, dict[str, Any]] = {}
        self._remote_meta_tasks: dict[str, asyncio.Task[None]] = {}
        self._remote_meta_last_fetch: dict[str, float] = {}
        self._host_streams: tuple[Any, Any] | None = None
        self._closed = False
        self._load_catalog_disk_cache()
        self._load_ui_state()

    def _ui_state_path(self) -> Path:
        return self.data_root / "sidebar_state.json"

    def _load_ui_state(self) -> None:
        path = self._ui_state_path()
        if not path.is_file():
            return
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        if not isinstance(raw, dict):
            return
        for key in ("pins", "mutes"):
            if isinstance(raw.get(key), list):
                self._ui_state[key] = [str(x) for x in raw[key] if isinstance(x, str)]
        for key in ("renames", "archived", "sleeping", "recent_dirs", "worktree_prefs"):
            if isinstance(raw.get(key), dict):
                self._ui_state[key] = dict(raw[key])

    def _save_ui_state(self) -> None:
        path = self._ui_state_path()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._ui_state, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(path)
        except OSError:
            pass

    def attach_process_streams(self, ctx: Any, streams: Any) -> None:
        """绑定宿主进程管道：容器 host-bridge 模式下由宿主机直连本机 Herdr 与 SSH。"""
        self._host_streams = (ctx, streams)
        for mid, client in list(self._clients.items()):
            self._clients.pop(mid, None)
            if isinstance(client, RemoteHerdrClient):
                asyncio.create_task(client.close())

    async def detach_process_streams(self) -> None:
        """在宿主管道 fiber 卸载前关闭所有基于它的桥接进程。"""
        for mid, client in list(self._clients.items()):
            if isinstance(client, RemoteHerdrClient):
                self._clients.pop(mid, None)
                await client.close()
        self._host_streams = None

    def attach_visual_renderer(self, renderer: VisualRenderer) -> None:
        """可选挂载 Visuals 插件提供的预检与自包含 HTML 渲染能力。"""
        self._visual_renderer = renderer

    def detach_visual_renderer(self) -> None:
        self._visual_renderer = None

    def attach_design_bridge(self, bridge: DesignBridge) -> None:
        """可选挂载 Design 插件提供的画布工具与 HTML 快照发布能力。"""
        self._design_bridge = bridge

    def detach_design_bridge(self) -> None:
        self._design_bridge = None

    def design_bridge(self) -> DesignBridge | None:
        return self._design_bridge

    def capabilities(self) -> dict[str, bool]:
        return {
            "visuals": self._visual_renderer is not None,
            "design": self._design_bridge is not None,
            "codex_speed_switch": True,
        }

    def _client_for(self, machine_id: str) -> LocalHerdrClient | RemoteHerdrClient:
        cfg = self.registry.get(machine_id)
        if not cfg:
            raise HerdrError("not_found", f"未知机器: {machine_id}")
        client = self._clients.get(machine_id)
        if client and client.machine == cfg:
            return client
        if isinstance(client, RemoteHerdrClient):
            asyncio.create_task(client.close())
        use_host_local = (
            cfg.transport == "local"
            and self._host_streams is not None
            and os.environ.get("AKASHIC_EXECUTION_MODE") == "host-bridge"
        )
        if cfg.transport == "local" and not use_host_local:
            new_client: LocalHerdrClient | RemoteHerdrClient = LocalHerdrClient(cfg)
        else:
            mid = cfg.id
            new_client = RemoteHerdrClient(
                cfg,
                host_streams=self._host_streams,
                local_on_host=use_host_local,
                reverse_handler=lambda op, params, _mid=mid: self.handle_mcp_rpc(_mid, op, params),
            )
        self._clients[machine_id] = new_client
        return new_client

    async def file_mtime(self, machine: str, path: str) -> int | None:
        return await self._client_for(machine).file_mtime(path)

    @staticmethod
    def _chat_stamp(data: bytes) -> str:
        """用最后一行的尾段检查历史是否已被重写，无需在监听记录里保存正文。"""
        tail = data[-129:-1].rsplit(b"\n", 1)[-1]
        return hashlib.sha256(tail).hexdigest()

    async def chat_cursor(self, pane: dict[str, Any]) -> ChatCursor | None:
        """冷窗格也找一次真实日志。没有可确认的游标时，保留通知但不猜测结果范围。"""
        try:
            async with asyncio.timeout(2):
                _, path = await self._chat_source(pane["machine_id"], pane)
                if not path:
                    return None
                client = self._client_for(pane["machine_id"])
                sample = await client.read_file_tail(path, max_bytes=16 * 1024)
                if not sample["data"] and sample["size"]:
                    sample = await client.read_file_tail(path, max_bytes=512 * 1024)
                if sample["exists"] and (sample["data"] or not sample["size"]):
                    return ChatCursor(hashlib.sha256(path.encode()).hexdigest(), sample["end_offset"], self._chat_stamp(sample["data"]))
        except (OSError, HerdrError, TimeoutError):
            logger.debug("无法确定监听的对话范围", exc_info=True)
        return None

    async def start(self) -> None:
        self.watches.restore()
        if os.environ.get("AKASHIC_EXECUTION_MODE") != "host-bridge":
            if self._local_mcp_server is None:
                self._local_mcp_server = LocalMcpSocketServer(
                    lambda op, params: self.handle_mcp_rpc("local", op, params),
                )
            try:
                await self._local_mcp_server.start()
            except OSError:
                pass
        for cfg in self.registry.list():
            self._ensure_watcher(cfg.id)

    def _cleanup_pane_state(self, q_key: str) -> None:
        self._queued_prompts.pop(q_key, None)
        self._pending_model_switches.pop(q_key, None)
        self._pending_permission_switches.pop(q_key, None)
        drain = self._pending_drain_tasks.pop(q_key, None)
        if drain and not drain.done():
            drain.cancel()
        self._pane_settings.pop(q_key, None)
        self._agy_mode_sample.pop(q_key, None)
        self._pane_locks.pop(q_key, None)
        self._remote_meta_cache.pop(q_key, None)
        for key in [k for k in self._pending_tools if k.startswith(q_key + ":")]:
            self._pending_tools.pop(key, None)
            self._chat_tails.pop(key, None)

    def _cleanup_machine_state(self, machine_id: str) -> None:
        task = self._remote_meta_tasks.pop(machine_id, None)
        if task and not task.done():
            task.cancel()
        self._remote_meta_last_fetch.pop(machine_id, None)
        prefix = f"{machine_id}/"
        keys = (
            {k for k in self._queued_prompts if k.startswith(prefix)}
            | {k for k in self._pending_model_switches if k.startswith(prefix)}
            | {k for k in self._pending_permission_switches if k.startswith(prefix)}
            | {k for k in self._pending_drain_tasks if k.startswith(prefix)}
            | {k for k in self._pane_settings if k.startswith(prefix)}
            | {k for k in self._agy_mode_sample if k.startswith(prefix)}
            | {k for k in self._pane_locks if k.startswith(prefix)}
            | {k for k in self._remote_meta_cache if k.startswith(prefix)}
        )
        for q_key in keys:
            self._cleanup_pane_state(q_key)

    async def close(self) -> None:
        self._closed = True
        self.watches.bind(None)
        for task in list(self._mcp_sync_tasks.values()):
            task.cancel()
        self._mcp_sync_tasks.clear()
        for task in list(self._catalog_inflight.values()):
            task.cancel()
        self._catalog_inflight.clear()
        for task in list(self._remote_meta_tasks.values()):
            task.cancel()
        self._remote_meta_tasks.clear()
        for task in list(self._pending_drain_tasks.values()):
            task.cancel()
        self._pending_drain_tasks.clear()
        watchers = list(self._watchers.values())
        for stop, task in watchers:
            stop.set()
            task.cancel()
        self._watchers.clear()
        await asyncio.gather(*(task for _, task in watchers), return_exceptions=True)
        for client in list(self._clients.values()):
            if isinstance(client, RemoteHerdrClient):
                await client.close()
        self._clients.clear()
        if self._local_mcp_server is not None:
            await self._local_mcp_server.close()
            self._local_mcp_server = None

    def _ensure_watcher(self, machine_id: str) -> None:
        if self._closed or machine_id in self._watchers:
            return
        stop = asyncio.Event()
        task = asyncio.create_task(self._watch_machine(machine_id, stop), name=f"herdr-watch-{machine_id}")
        self._watchers[machine_id] = (stop, task)

    async def _stop_watcher(self, machine_id: str) -> None:
        entry = self._watchers.pop(machine_id, None)
        if entry:
            entry[0].set()
            entry[1].cancel()
        client = self._clients.pop(machine_id, None)
        if isinstance(client, RemoteHerdrClient):
            await client.close()
        self._snapshots.pop(machine_id, None)
        self._cleanup_machine_state(machine_id)

    def _broadcast(self, payload: dict[str, Any]) -> None:
        for q in list(self._subscribers):
            if q.full():
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                q.put_nowait(payload)
            except asyncio.QueueFull:
                pass

    def subscribe_updates(self) -> asyncio.Queue[dict[str, Any]]:
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=64)
        self._subscribers.add(q)
        return q

    def unsubscribe_updates(self, q: asyncio.Queue[dict[str, Any]]) -> None:
        self._subscribers.discard(q)

    def _pane_seen_since_ms(self, machine_id: str, pane_id: str) -> float:
        q_key = f"{machine_id}/{pane_id}"
        seen = self._pane_first_seen.get(q_key)
        if seen is None:
            seen = time.time() * 1000.0
            self._pane_first_seen[q_key] = seen
        return seen

    @staticmethod
    def _extract_session_id_from_path(agent: str, path: str) -> str:
        low = agent.lower()
        if low == "agy":
            m = re.search(r"/brain/([0-9a-fA-F-]{6,80})/", path)
            return m.group(1).lower() if m else ""
        if low == "codex":
            m = re.search(r"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})\.jsonl$", path)
            return m.group(1).lower() if m else ""
        return ""

    def _pane_discovery_context(
        self,
        machine_id: str,
        pane_id: str,
        agent: str,
        cwd: str,
    ) -> tuple[float, set[str], bool]:
        """构造对齐 Alma jGe/Jia 的回退上下文：(since_ms, excluded_ids, has_cwd_rival)。"""
        since_ms = self._pane_seen_since_ms(machine_id, pane_id)
        ag_low = agent.lower()
        excluded: set[str] = set()
        has_rival = False
        norm_cwd = cwd.rstrip("/\\") if cwd else ""
        snap = self._snapshots.get(machine_id)
        if isinstance(snap, dict):
            for proj in snap.get("projects") or []:
                proj_cwd = str(proj.get("cwd") or "")
                for sess in proj.get("sessions") or []:
                    other_pid = str(sess.get("pane_id") or "")
                    if not other_pid or other_pid == pane_id:
                        continue
                    other_sess = sess.get("agent_session") if isinstance(sess.get("agent_session"), dict) else None
                    other_ag = str((other_sess or {}).get("agent") or sess.get("agent") or "").lower()
                    if other_ag != ag_low:
                        continue
                    other_val = str((other_sess or {}).get("value") or "").strip().lower()
                    if other_val:
                        excluded.add(other_val)
                    else:
                        cached = self._pane_transcript_cache.get((machine_id, ag_low, other_pid))
                        if cached:
                            cid = self._extract_session_id_from_path(ag_low, cached[1])
                            if cid:
                                excluded.add(cid)
                        other_cwd = str(sess.get("cwd") or proj_cwd).rstrip("/\\")
                        if norm_cwd and other_cwd and other_cwd == norm_cwd:
                            has_rival = True
        for (mid, cag, cpid), (_, cpath) in self._pane_transcript_cache.items():
            if mid == machine_id and cag == ag_low and cpid != pane_id:
                cid = self._extract_session_id_from_path(ag_low, cpath)
                if cid:
                    excluded.add(cid)
        return since_ms, excluded, has_rival

    def _wake(self, machine_id: str) -> None:
        self._reconcile_wake.setdefault(machine_id, asyncio.Event()).set()

    def _has_active_work(self, machine_id: str) -> bool:
        if hasattr(self, "watches") and self.watches.active(machine_id):
            return True
        snap = self._snapshots.get(machine_id)
        if not isinstance(snap, dict) or not snap.get("online"):
            return False
        for proj in snap.get("projects") or []:
            for sess in proj.get("sessions") or []:
                if sess.get("agent_status") in ("working", "blocked"):
                    return True
        return False

    def _patch_snapshot_pane_status(self, machine_id: str, pane_id: str, status: str) -> None:
        snap = self._snapshots.get(machine_id)
        if not isinstance(snap, dict):
            return
        for proj in snap.get("projects") or []:
            for sess in proj.get("sessions") or []:
                if str(sess.get("pane_id") or "") == pane_id:
                    sess["agent_status"] = status
                    if status in ("working", "blocked"):
                        self._wake(machine_id)
                    return

    async def _watch_machine(self, machine_id: str, stop: asyncio.Event) -> None:
        backoff = 1.0
        while not stop.is_set() and not self._closed:
            cfg = self.registry.get(machine_id)
            if not cfg:
                break
            reconcile_task: asyncio.Task[None] | None = None
            try:
                await self.refresh_machine(machine_id)
                backoff = 1.0
                client = self._client_for(machine_id)

                async def on_event(ev: dict[str, Any]) -> None:
                    await self.refresh_machine(machine_id, broadcast=False)
                    self._broadcast({"type": "event", "machine_id": machine_id, "event": ev.get("event")})

                async def reconcile_loop() -> None:
                    wake = self._reconcile_wake.setdefault(machine_id, asyncio.Event())
                    while not stop.is_set():
                        wake.clear()
                        interval = 3.0 if self._has_active_work(machine_id) else 30.0
                        if self._snapshots.get(machine_id, {}).get("online"):
                            interval = self.watches.interval(machine_id, interval)
                        try:
                            await asyncio.wait_for(wake.wait(), timeout=interval)
                        except TimeoutError:
                            await self.refresh_machine(machine_id)

                reconcile_task = asyncio.create_task(reconcile_loop(), name=f"herdr-reconcile-{machine_id}")
                await client.subscribe(on_event, stop)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.debug("Herdr subscription failed", exc_info=True)
                self._snapshots[machine_id] = {
                    "id": cfg.id,
                    "label": cfg.label,
                    "transport": cfg.transport,
                    "ssh_target": cfg.ssh_target,
                    "session": cfg.session,
                    "online": False,
                    "error": str(exc),
                    "projects": [],
                }
                self._broadcast({"type": "status", "machine_id": machine_id, "online": False})
                try:
                    await asyncio.wait_for(stop.wait(), timeout=backoff)
                except TimeoutError:
                    backoff = min(15.0, backoff * 1.8)
            finally:
                if reconcile_task is not None:
                    reconcile_task.cancel()
                    await asyncio.gather(reconcile_task, return_exceptions=True)

    async def refresh_machine(self, machine_id: str, *, broadcast: bool = True) -> dict[str, Any]:
        # One caller consumes all requests made since the last fetch began.
        self._dirty.add(machine_id)
        if broadcast:
            self._broadcast_requested.add(machine_id)
        async with self._refresh_locks.setdefault(machine_id, asyncio.Lock()):
            if machine_id not in self._dirty:
                return self._snapshots[machine_id]
            self._dirty.remove(machine_id)
            notify = machine_id in self._broadcast_requested
            self._broadcast_requested.discard(machine_id)
            return await self._refresh_once(machine_id, notify)

    async def _sample_foreground(self, client: LocalHerdrClient | RemoteHerdrClient, pane: dict[str, Any]) -> None:
        """从目标机器的前台进程补齐 Claude 会话 ID 或采样 Agy 模式。"""
        key = pane["id"]
        agent = pane["agent"]
        expected = (pane.get("agent_session") or {}).get("value")
        if agent == "claude" and expected:
            return
        if agent == "agy":
            terminal = pane["terminal_id"]
            sampled_terminal, last = self._agy_mode_sample.get(key, ("", 0.0))
            now = time.monotonic()
            if terminal == sampled_terminal and now - last < 10:
                return
            self._agy_mode_sample[key] = (terminal, now)
        try:
            async with asyncio.timeout(1):
                profile = await client.foreground_profile(pane["pane_id"], agent)
        except (HerdrError, OSError, TimeoutError):
            logger.debug("无法读取前台进程 %s", key, exc_info=True)
            return
        if agent == "claude":
            if profile.get("id"):
                pane["agent_session"] = {"agent": "claude", "kind": "id", "value": profile["id"]}
            return
        if profile.get("permission") and (not expected or expected == profile.get("id")):
            settings = self._pane_settings.setdefault(key, {})
            settings["permission"] = normalize_permission_mode("agy", profile["permission"])

    async def _refresh_once(self, machine_id: str, broadcast: bool) -> dict[str, Any]:
        cfg = self.registry.get(machine_id)
        if not cfg:
            raise HerdrError("not_found", f"未知机器: {machine_id}")
        client = self._client_for(machine_id)
        targets = self.watches.targets(machine_id)
        # 发送前采样到的 idle/done 不能结算首条指令，哪怕期间另一个协程已经发出。
        queued = {key for key in self._queued_prompts if key.startswith(f"{machine_id}/")}
        sampled_at = now_ms()
        try:
            raw = await client.snapshot()
            if raw.get("online") is False:
                raise HerdrError("offline", str(raw.get("error") or "Herdr 离线"))
            if not all(isinstance(raw.get(key), list) for key in ("workspaces", "tabs", "panes")):
                raise HerdrError("invalid_snapshot", "Herdr 快照缺少窗格拓扑")
            snap = normalize_snapshot(cfg, raw)
        except Exception as exc:
            logger.debug("Herdr snapshot failed", exc_info=True)
            snap = {
                "id": cfg.id,
                "label": cfg.label,
                "transport": cfg.transport,
                "ssh_target": cfg.ssh_target,
                "session": cfg.session,
                "online": False,
                "error": str(exc),
                "projects": [],
            }
        prev = self._snapshots.get(machine_id)
        blockers: dict[str, str] = {}
        # 刷新快照时保留已确认设置，并对落定窗格调度非破坏性排队切换排空
        if snap.get("online"):
            await asyncio.gather(*(
                self._sample_foreground(client, pane)
                for project in snap["projects"] for pane in project["sessions"]
                if pane["agent"] in ("agy", "claude") and not pane["exited"] and not pane["launch_pending"]
            ))
            if (
                (self._visual_renderer is not None or self._design_bridge is not None)
                and machine_id not in self._mcp_script_by_machine
                and machine_id not in self._mcp_sync_tasks
                and not self._closed
            ):
                self._mcp_sync_tasks[machine_id] = asyncio.create_task(
                    self._background_sync_mcp_assets(machine_id),
                    name=f"herdr-mcp-sync-{machine_id}",
                )
            blockers = await self._probe_watch_screens(client, machine_id, snap, targets)
            missing = queued.copy()
            for proj in snap.get("projects") or []:
                for sess in proj.get("sessions") or []:
                    pid = str(sess.get("pane_id") or "")
                    if not pid:
                        continue
                    q_key = f"{machine_id}/{pid}"
                    missing.discard(q_key)
                    cached_cfg = self._pane_settings.get(q_key)
                    if cached_cfg:
                        if cached_cfg.get("model") and not sess.get("model"):
                            sess["model"] = cached_cfg["model"]
                        if cached_cfg.get("effort") and not sess.get("effort"):
                            sess["effort"] = cached_cfg["effort"]
                        if cached_cfg.get("speed") and not sess.get("speed"):
                            sess["speed"] = cached_cfg["speed"]
                        if cached_cfg.get("permission") and not sess.get("permission"):
                            sess["permission"] = cached_cfg["permission"]
                    st = str(sess.get("agent_status") or "")
                    ready = st in ("idle", "done") and not sess.get("launch_pending")
                    if q_key in queued and (ready or sess["exited"] or not sess["agent"]):
                        self._schedule_pending_drain(machine_id, pid)
                    elif ready and (q_key in self._pending_model_switches or q_key in self._pending_permission_switches):
                        self._schedule_pending_drain(machine_id, pid)
            for key in missing:
                self._schedule_pending_drain(machine_id, key.removeprefix(f"{machine_id}/"))
        if snap["online"] and targets:
            # Only protocol/file RPCs run under the refresh lock. Watch transitions
            # are synchronous and wake jobs through events after persisting.
            mtimes: dict[str, int | None] = dict.fromkeys(targets)
            for wid, path in targets.items():
                if path:
                    try:
                        mtimes[wid] = await client.file_mtime(path)
                    except (HerdrError, OSError, ValueError):
                        logger.warning("Cannot check done_file %s on %s", path, machine_id, exc_info=True)
            # 在同一份快照上冻结结束位置。多个会话旁听同一窗格只取一次尾部。
            panes = {p["pane_id"]: p for project in snap["projects"] for p in project["sessions"]}
            due: dict[str, dict[str, Any]] = {}
            for wid in targets:
                watch = self.watches.records.get(wid)
                if not watch or watch.state != "watching" or watch.chat_offset is None:
                    continue
                pane = panes.get(watch.pane_id)
                if pane and (pane["agent_status"] == "blocked" or (
                    pane["agent_status"] in ("idle", "done") and (not watch.settle_seconds or watch.pending_since_ms is not None)
                    and pane["id"] not in queued
                )):
                    due[watch.pane_id] = pane
            samples = await asyncio.gather(*(self.chat_cursor(p) for p in due.values()))
            cursors = dict(zip(due, samples, strict=True))
            try:
                self.watches.on_snapshot(
                    machine_id, snap, mtimes, sampled_at=sampled_at, blockers=blockers, cursors=cursors, queued=queued,
                )
            except OSError:
                logger.exception("Herdr watch persistence failed on %s, will retry", machine_id)
        was_active = self._has_active_work(machine_id)
        self._snapshots[machine_id] = snap
        if not was_active and self._has_active_work(machine_id):
            self._wake(machine_id)
        if broadcast and snap != prev:
            self._broadcast({"type": "snapshot", "machine_id": machine_id})
        return snap

    async def _probe_watch_screens(
        self, client: Any, machine_id: str, snap: dict[str, Any], targets: dict[str, str]
    ) -> dict[str, str]:
        """复核已监听的停顿和 Agy 主动提示，避免把交互问题当成最终答复。"""
        watched_panes: dict[str, AgentWatch] = {}
        for wid in targets:
            w = self.watches.records.get(wid)
            if w and w.machine_id == machine_id and w.state == "watching":
                _ = watched_panes.setdefault(w.pane_id, w)
        blockers: dict[str, str] = {}
        for proj in snap["projects"]:
            for sess in proj["sessions"]:
                pid = str(sess.get("pane_id") or "")
                w = watched_panes.get(pid)
                if sess.get("exited") or sess.get("launch_pending"):
                    continue
                # Agy 有时已报 done，标题仍标明需要输入。标题仅触发读屏，不决定结果。
                needs_input = sess.get("agent") == "agy" and bool(
                    re.match(r"^⚑\s*\d+\s+needs? you\b", str(sess.get("terminal_title") or ""))
                )
                blocked = sess.get("agent_status") == "blocked"
                queued = sess["id"] in self._queued_prompts
                if not (queued or w or needs_input or (blocked and sess.get("agent") == "agy")):
                    continue
                if not queued and not blocked and sess.get("agent_status") not in ("idle", "unknown", "done"):
                    continue
                try:
                    vis = await client.call(
                        "pane.read", {"pane_id": pid, "source": "visible", "format": "text"}, timeout=2.5
                    )
                except (HerdrError, OSError, ValueError, TimeoutError):
                    vis = {}
                vis_text = str(((vis.get("read") if isinstance(vis, dict) else None) or {}).get("text") or "")
                if not vis_text.strip():
                    if queued:
                        sess["launch_pending"] = True
                    continue
                allow_generic = needs_input or bool(w and not w.seen_working and not w.seen_seq_advance)
                prompt = parse_blocked_screen(vis_text) if blocked or queued else detect_missed_blocker(vis_text, allow_generic=allow_generic)
                if prompt:
                    sess["agent_status"] = "blocked"
                    q = str(prompt.get("question") or "").strip()
                    if q:
                        blockers[pid] = q
                        # 换题时序号未必变化。移动光标和勾选都还在同一题。
                        labels = [{"number": o["number"], "label": o["label"]} for o in prompt["options"]]
                        sess["question_id"] = (
                            prompt["fingerprint"] if queued or prompt["kind"] == "agy_approval" else prompt_fingerprint(q, labels)
                        )
                elif is_startup_waiting_screen(vis_text):
                    sess["launch_pending"] = True
                elif queued:
                    visible = classify_visible_screen(vis_text)
                    if visible == "working":
                        sess["launch_pending"] = True
                    elif blocked and visible == "idle":
                        # 与 get_chat 一致，纠正由 Codex 底部警告引起的假阻塞。
                        sess["agent_status"] = "idle"
        return blockers

    @staticmethod
    def _apply_session_meta(sess: dict[str, Any], meta: dict[str, Any]) -> None:
        raw_title = str(sess.get("title") or "")
        meta_title = str(meta.get("title") or "").strip()
        if meta_title and is_generic_pane_title(raw_title):
            sess["raw_title"] = raw_title
            sess["title"] = meta_title
        for key in ("model", "effort", "speed"):
            if meta.get(key) and (sess.get("agent") == "codex" or not sess.get(key)):
                sess[key] = str(meta[key])
        if meta.get("permission") and not sess.get("permission"):
            sess["permission"] = str(meta["permission"])
        last_active = meta.get("last_active_ms")
        if isinstance(last_active, (int, float)) and int(last_active) > int(sess.get("last_active_ms") or 0):
            sess["last_active_ms"] = int(last_active)

    def _schedule_remote_meta_refresh(self, machine_id: str, items: list[dict[str, Any]]) -> None:
        if self._closed or not items:
            return
        existing = self._remote_meta_tasks.get(machine_id)
        if existing and not existing.done():
            return
        self._remote_meta_last_fetch[machine_id] = time.monotonic()

        async def _run() -> None:
            try:
                client = self._client_for(machine_id)
                if not isinstance(client, RemoteHerdrClient):
                    return
                metas = await client.session_metas(items)
                changed = False
                for item in items:
                    pid = str(item.get("pane_id") or "")
                    if not pid:
                        continue
                    q_key = f"{machine_id}/{pid}"
                    new_meta = metas.get(pid) or {}
                    prev_meta = self._remote_meta_cache.get(q_key)
                    if new_meta:
                        if prev_meta != new_meta:
                            changed = True
                        self._remote_meta_cache[q_key] = new_meta
                    elif prev_meta is None:
                        self._remote_meta_cache[q_key] = {}
                if changed and not self._closed:
                    self._broadcast({"type": "meta_updated", "machine_id": machine_id})
            except Exception:
                logger.debug("Remote metadata refresh failed", exc_info=True)
            finally:
                if self._remote_meta_tasks.get(machine_id) is asyncio.current_task():
                    self._remote_meta_tasks.pop(machine_id, None)

        self._remote_meta_tasks[machine_id] = asyncio.create_task(_run(), name=f"herdr-meta-{machine_id}")

    async def mentions(self) -> list[dict[str, str]]:
        """从在场快照构建输入框候选。无需逐个读取聊天、屏幕或模型目录。"""
        await asyncio.gather(*(self.machine_snapshot(cfg.id) for cfg in self.registry.list()))
        return self.cached_mentions()

    def cached_mentions(self) -> list[dict[str, str]]:
        """准备模型上下文时只访问已有快照，避免为每步推理连接远端。"""
        rows: list[dict[str, str]] = []
        for machine in self._snapshots.values():
            for project in machine["projects"]:
                for pane in project["sessions"]:
                    token = pane_mention(pane)
                    if not token or pane["id"] in self._ui_state["archived"]:
                        continue
                    rows.append({
                        "token": token[1:], "agent": pane["agent"], "name": pane["agent_name"],
                        "title": self._ui_state["renames"].get(pane["id"]) or pane["title"],
                        "project": project["label"], "branch": project["branch"],
                        "machine": machine["label"], "status": pane["agent_status"],
                    })
        return rows

    async def machine_snapshot(self, machine_id: str, refresh: bool = False) -> dict[str, Any]:
        if refresh or machine_id not in self._snapshots:
            return await self.refresh_machine(machine_id)
        return self._snapshots[machine_id]

    def pane_meta(self, machine_id: str, pane_id: str) -> dict[str, Any] | None:
        pane = self._find_pane_meta(machine_id, pane_id)
        return pane.copy() if pane else None

    def pane_title(self, machine_id: str, pane: dict[str, Any]) -> str:
        key = f"{machine_id}/{pane['pane_id']}"
        return str(self._ui_state["renames"].get(key) or pane["title"])

    async def fleet_snapshot(self, refresh: bool = False) -> dict[str, Any]:
        machines: list[dict[str, Any]] = []
        blocked_count = 0
        working_count = 0
        for cfg in self.registry.list():
            snap = await self.machine_snapshot(cfg.id, refresh)
            machines.append(snap)
            use_host_local = (
                cfg.transport == "local"
                and self._host_streams is not None
                and os.environ.get("AKASHIC_EXECUTION_MODE") == "host-bridge"
            )
            use_local_fs = cfg.transport == "local" and not use_host_local
            remote_meta_items: list[dict[str, Any]] = []
            need_remote_refresh = False
            now_mono = time.monotonic()
            last_meta_fetch = self._remote_meta_last_fetch.get(cfg.id, 0.0)
            for proj in snap.get("projects", []):
                proj_cwd = str(proj.get("cwd") or "")
                for sess in proj.get("sessions", []):
                    st = sess.get("agent_status")
                    if st == "blocked":
                        blocked_count += 1
                    elif st == "working":
                        working_count += 1
                    pid = str(sess.get("pane_id") or "")
                    q_key = f"{cfg.id}/{pid}"
                    agent_sess = sess.get("agent_session") if isinstance(sess.get("agent_session"), dict) else None
                    agent = str(sess.get("agent") or "")
                    if not agent and agent_sess and agent_sess.get("agent"):
                        agent = str(agent_sess["agent"])
                        sess["agent"] = agent
                    cached_cfg = self._pane_settings.get(q_key)
                    if cached_cfg:
                        if cached_cfg.get("model"):
                            sess["model"] = cached_cfg["model"]
                        if cached_cfg.get("effort"):
                            sess["effort"] = cached_cfg["effort"]
                        if cached_cfg.get("speed"):
                            sess["speed"] = cached_cfg["speed"]
                        if cached_cfg.get("permission"):
                            sess["permission"] = cached_cfg["permission"]
                    if use_local_fs and agent:
                        sess_cwd = str(sess.get("cwd") or proj_cwd)
                        since_ms, excluded_ids, has_cwd_rival = self._pane_discovery_context(
                            cfg.id, pid, agent, sess_cwd
                        )
                        path = locate_local_transcript(
                            agent,
                            str(agent_sess.get("kind") or "") if agent_sess else "",
                            str(agent_sess.get("value") or "") if agent_sess else "",
                            sess_cwd,
                            pane_id=pid,
                            herdr_session=cfg.session,
                            terminal_title=str(sess.get("terminal_title") or ""),
                            since_ms=since_ms,
                            excluded_ids=excluded_ids,
                            has_cwd_rival=has_cwd_rival,
                        )
                        if path:
                            try:
                                sess["last_active_ms"] = int(path.stat().st_mtime * 1000)
                            except OSError:
                                pass
                            meta = extract_session_meta(agent, path)
                            self._apply_session_meta(sess, meta)
                        elif agent.lower() == "agy" and agent_sess and agent_sess.get("value"):
                            native_t = lookup_agy_native_title(str(agent_sess["value"]))
                            if native_t:
                                self._apply_session_meta(sess, {"title": native_t})
                    elif not use_local_fs and agent:
                        sess_cwd = str(sess.get("cwd") or proj_cwd)
                        cached_meta = self._remote_meta_cache.get(q_key)
                        if cached_meta:
                            self._apply_session_meta(sess, cached_meta)
                        since_ms, excluded_ids, has_cwd_rival = self._pane_discovery_context(
                            cfg.id, pid, agent, sess_cwd
                        )
                        remote_meta_items.append(
                            {
                                "pane_id": pid,
                                "agent": agent,
                                "kind": str(agent_sess.get("kind") or "") if agent_sess else "",
                                "value": str(agent_sess.get("value") or "") if agent_sess else "",
                                "cwd": sess_cwd,
                                "terminal_title": str(sess.get("terminal_title") or ""),
                                "since_ms": since_ms,
                                "excluded_ids": sorted(excluded_ids),
                                "has_cwd_rival": has_cwd_rival,
                            }
                        )
                        age = now_mono - last_meta_fetch
                        if cached_meta is None or age >= 10.0 or (age >= 2.5 and is_generic_pane_title(str(sess.get("title") or ""))):
                            need_remote_refresh = True
                    if agent and not sess.get("permission"):
                        sess["permission"] = default_permission_mode(agent)
                    sess["title"] = self.pane_title(cfg.id, sess)
                    sess["pinned"] = q_key in self._ui_state["pins"]
                    sess["muted"] = q_key in self._ui_state["mutes"]
                    sess["archived"] = q_key in self._ui_state["archived"]
                    sess["sleeping"] = q_key in self._ui_state["sleeping"]
                    if q_key in self._pending_model_switches:
                        pm, pe = self._pending_model_switches[q_key]
                        sess["pending_model"] = {"model": pm, "effort": pe}
                        if st in ("idle", "done"):
                            self._schedule_pending_drain(cfg.id, pid)
                    else:
                        sess["pending_model"] = None
                    if q_key in self._pending_permission_switches:
                        pp = self._pending_permission_switches[q_key]
                        sess["pending_permission"] = pp
                        if st in ("idle", "done"):
                            self._schedule_pending_drain(cfg.id, pid)
                    else:
                        sess["pending_permission"] = None
            if snap.get("online") and remote_meta_items and (need_remote_refresh or refresh):
                self._schedule_remote_meta_refresh(cfg.id, remote_meta_items)
            if snap.get("online") and cfg.id not in self._warmed_machines and not self._closed:
                self._warmed_machines.add(cfg.id)
                for kind in ("codex", "agy", "claude"):
                    self._schedule_catalog_fetch(cfg.id, kind)
        return {
            "machines": machines,
            "harnesses": list(HARNESS_CATALOG),
            "blocked_count": blocked_count,
            "working_count": working_count,
            "archived_count": len(self._ui_state["archived"]),
            "worktree_prefs": dict(self._ui_state["worktree_prefs"]),
            "recent_dirs": dict(self._ui_state["recent_dirs"]),
        }

    def _catalog_cache_path(self) -> Path:
        return self.data_root / "catalog_cache.json"

    def _load_catalog_disk_cache(self) -> None:
        path = self._catalog_cache_path()
        if not path.is_file():
            return
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        if not isinstance(raw, dict):
            return
        now_wall = time.time()
        now_mono = time.monotonic()
        for k, entry in raw.items():
            if not isinstance(k, str) or "|" not in k or not isinstance(entry, dict):
                continue
            saved_at = entry.get("saved_at")
            data = entry.get("data")
            if not isinstance(saved_at, (int, float)) or not isinstance(data, dict):
                continue
            if now_wall - float(saved_at) > 86400 or data.get("state") != "ready":
                continue
            mid, kind = k.split("|", 1)
            if kind == "codex" and any("speeds" not in m for m in data.get("models", []) if isinstance(m, dict)):
                continue  # 缺少速度能力的旧目录需要重新探测。
            # 标记为可立即展示，同时超过 300s 后台自动刷新
            self._catalog_cache[(mid, kind)] = (now_mono - 240.0, data)

    def _save_catalog_disk_cache(self) -> None:
        path = self._catalog_cache_path()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            now_wall = time.time()
            payload: dict[str, object] = {}
            for (mid, kind), (_, data) in self._catalog_cache.items():
                if data.get("state") == "ready":
                    payload[f"{mid}|{kind}"] = {"saved_at": now_wall, "data": data}
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            tmp.replace(path)
        except OSError:
            pass

    def _schedule_catalog_fetch(self, machine_id: str, kind: str) -> asyncio.Task[dict[str, object]]:
        key = (machine_id, kind.strip().lower())
        existing = self._catalog_inflight.get(key)
        if existing and not existing.done():
            return existing

        async def _run() -> dict[str, object]:
            try:
                data = await self._client_for(machine_id).model_catalog(key[1])
                self._catalog_cache[key] = (time.monotonic(), data)
                if data.get("state") == "ready":
                    self._save_catalog_disk_cache()
                return data
            finally:
                if self._catalog_inflight.get(key) is task:
                    self._catalog_inflight.pop(key, None)

        task = asyncio.create_task(_run())
        self._catalog_inflight[key] = task
        return task

    async def model_catalog(self, machine_id: str, kind: str, *, refresh: bool = False) -> dict[str, object]:
        key = (machine_id, kind.strip().lower())
        now = time.monotonic()
        if not refresh and key in self._catalog_cache:
            ts, cached = self._catalog_cache[key]
            ttl = 300.0 if cached.get("state") == "ready" else 15.0
            if now - ts < ttl:
                return cached
            # 有已就绪缓存时：先返回并静默刷新，不让用户盯着"正在读取模型…"等待 5 秒。
            if cached.get("state") == "ready":
                self._schedule_catalog_fetch(machine_id, key[1])
                return cached
        task = self._schedule_catalog_fetch(machine_id, key[1])
        return await task

    async def upsert_machine(self, row: dict[str, Any]) -> dict[str, Any]:
        cfg = self.registry.upsert(row)
        self._mcp_script_by_machine.pop(cfg.id, None)
        await self._stop_watcher(cfg.id)
        self._ensure_watcher(cfg.id)
        return await self.refresh_machine(cfg.id)

    async def remove_machine(self, machine_id: str) -> None:
        self.registry.remove(machine_id)
        self._mcp_script_by_machine.pop(machine_id, None)
        await self._stop_watcher(machine_id)
        prefix = f"{machine_id}/"
        for key in [k for k in self._pending_tools if k.startswith(prefix)]:
            self._pending_tools.pop(key, None)
            self._chat_tails.pop(key, None)
        for key in [k for k in self._queued_prompts if k.startswith(prefix)]:
            self._queued_prompts.pop(key, None)
        for key in [k for k in self._pane_locks if k.startswith(prefix)]:
            self._pane_locks.pop(key, None)
        for ck in [k for k in self._transcript_cache if k[0] == machine_id]:
            self._transcript_cache.pop(ck, None)
        self._broadcast({"type": "snapshot", "machine_id": machine_id})

    async def create_project(self, machine_id: str, cwd: str, label: str = "") -> dict[str, Any]:
        client = self._client_for(machine_id)
        await client.ensure_server()
        params: dict[str, Any] = {"cwd": cwd}
        if label.strip():
            params["label"] = label.strip()
        res = await client.call("workspace.create", params, timeout=12.0)
        await self.refresh_machine(machine_id)
        return res

    async def _check_codex_options(self, machine_id: str, model: str, speed: str, effort: str) -> None:
        """在创建工作树或窗格前，向目标机器核实加速和持续工作能力。"""
        if speed not in ("", "default", "fast", "ultrafast"):
            raise HerdrError("bad_request", "Codex 速度可选 default、fast 或 ultrafast")
        if effort and effort not in _EFFORT and effort != "persistent":
            raise HerdrError("bad_request", "无法识别所选的 Codex 推理强度")
        accelerated = speed in ("fast", "ultrafast")
        if not accelerated and effort != "persistent":
            return
        if not model:
            raise HerdrError("bad_request", "请先选择模型，以便核实目标机器支持的速度与推理强度")
        catalog = await self.model_catalog(machine_id, "codex")
        models = cast(list[dict[str, Any]], catalog.get("models", []))
        selected = next((r for r in models if r.get("id") == model), None)
        if catalog.get("state") != "ready" or not selected:
            raise HerdrError("bad_request", f"无法在目标机器的 Codex 目录中确认 {model}")
        if accelerated and speed not in selected.get("speeds", ()):
            raise HerdrError("bad_request", f"{model} 不支持 {speed}，请更换速度或模型")
        if effort and effort not in selected.get("efforts", ()):
            raise HerdrError("bad_request", f"{model} 不支持 {effort} 推理强度")

    async def create_session(
        self,
        *,
        machine_id: str,
        cwd: str = "",
        workspace_id: str = "",
        worktree_branch: str = "",
        agent_kind: str = "codex",
        model: str = "",
        effort: str = "",
        speed: str = "",
        permission: str = "",
        title: str = "",
        prompt: str = "",
        image_paths: list[str] | None = None,
        before_send: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
    ) -> dict[str, Any]:
        speed = speed.strip().lower()
        if agent_kind == "codex":
            model, effort = model.strip(), effort.strip().lower()
            await self._check_codex_options(machine_id, model, speed, effort)
        elif speed:
            raise HerdrError("bad_request", "speed 仅支持 Codex 会话")
        client = self._client_for(machine_id)
        await client.ensure_server()
        ws_id = workspace_id.strip()
        target_cwd = cwd.strip()
        pane_id = ""

        if worktree_branch.strip():
            if not ws_id:
                raise HerdrError("bad_request", "创建 git worktree 需要先选择一个已有项目 workspace")
            wt = await client.call("worktree.create", {"workspace_id": ws_id, "branch": worktree_branch.strip()}, timeout=20.0)
            wt_ws = (wt.get("workspace") or {}).get("workspace_id")
            wt_pane = (wt.get("root_pane") or {}).get("pane_id")
            wt_info = wt.get("worktree") or {}
            if isinstance(wt_info, dict) and wt_info.get("path"):
                target_cwd = str(wt_info["path"])
            if wt_ws and wt_pane:
                ws_id = str(wt_ws)
                pane_id = str(wt_pane)

        if not pane_id:
            if not ws_id:
                ws_res = await client.call(
                    "workspace.create",
                    {"cwd": target_cwd or "~", **({"label": Path(target_cwd).name} if target_cwd else {})},
                    timeout=12.0,
                )
                ws_id = str((ws_res.get("workspace") or {}).get("workspace_id") or "")
                pane_id = str((ws_res.get("root_pane") or {}).get("pane_id") or "")
            else:
                tab_params: dict[str, Any] = {"workspace_id": ws_id}
                if target_cwd:
                    tab_params["cwd"] = target_cwd
                if title.strip():
                    tab_params["label"] = title.strip()
                tab_res = await client.call("tab.create", tab_params, timeout=12.0)
                pane_id = str((tab_res.get("root_pane") or {}).get("pane_id") or "")

        if not pane_id:
            raise HerdrError("create_failed", "未能获取新建窗格 ID")

        # 立即锚定新窗格的诞生时间并清除可能复用的旧窗格缓存，避免启动首秒串台到同目录历史会话。
        self._pane_first_seen[f"{machine_id}/{pane_id}"] = time.time() * 1000.0
        for key in [k for k in self._pane_transcript_cache if k[0] == machine_id and k[2] == pane_id]:
            self._pane_transcript_cache.pop(key, None)

        agent_name = _make_agent_name(agent_kind)
        norm_permission = normalize_permission_mode(agent_kind, permission, strict=False)
        mcp_script = await self.ensure_machine_mcp_assets(machine_id)
        launch_args = build_launch_args(
            agent_kind,
            model=model,
            effort=effort,
            permission=norm_permission,
            speed=speed,
            mcp_script_path=mcp_script,
        )
        start_params: dict[str, Any] = {
            "name": agent_name,
            "kind": agent_kind,
            "pane_id": pane_id,
            "timeout_ms": 45_000,
        }
        if launch_args:
            start_params["args"] = launch_args

        blocked_on_start = False
        for attempt in range(4):
            try:
                await client.call("agent.start", start_params, timeout=50.0)
                break
            except HerdrError as exc:
                if exc.code == "agent_not_ready":
                    blocked_on_start = True
                    break
                if attempt < 3 and "not an available shell" in str(exc):
                    await asyncio.sleep(0.6)
                    continue
                raise

        # 等待 Herdr 完成 launch_pending 并让启动期信任弹窗有机会渲染。
        if not blocked_on_start:
            for _ in range(25):
                raw_snap = await client.snapshot()
                raw_agents = raw_snap.get("agents")
                agents_raw: list[Any] = raw_agents if isinstance(raw_agents, list) else []
                ag_rec = next((a for a in agents_raw if isinstance(a, dict) and a.get("pane_id") == pane_id), None)
                if ag_rec and not ag_rec.get("launch_pending") and ag_rec.get("agent_status") not in (None, "", "unknown"):
                    if ag_rec.get("agent_status") == "blocked":
                        blocked_on_start = True
                    break
                await asyncio.sleep(0.5)
            if not blocked_on_start and agent_kind == "codex":
                await asyncio.sleep(1.5)
            try:
                vis = await client.call("pane.read", {"pane_id": pane_id, "source": "visible", "format": "text"}, timeout=4.0)
                vis_text = str((vis.get("read") or {}).get("text") or "")
                if parse_blocked_screen(vis_text):
                    blocked_on_start = True
            except HerdrError:
                pass

        created = {
            "machine_id": machine_id, "workspace_id": ws_id, "pane_id": pane_id,
            "agent": agent_kind, "agent_name": agent_name, "blocked_on_start": blocked_on_start,
            **({"speed": speed} if speed else {}),
        }
        if before_send:
            await self.refresh_machine(machine_id, broadcast=False)
            pane = self._find_pane_meta(machine_id, pane_id) or {}
            if pane.get("agent_status") == "blocked":
                blocked_on_start = created["blocked_on_start"] = True
            await before_send({
                **created, "baseline_seq": pane.get("state_change_seq"),
                "terminal_id": pane.get("terminal_id", ""),
                "baseline_status": pane.get("agent_status", "unknown"),
            })

        if prompt.strip() or image_paths:
            if blocked_on_start:
                self._queued_prompts[f"{machine_id}/{pane_id}"] = (prompt, image_paths, agent_name)
            else:
                await self.send_prompt(machine_id, pane_id, prompt, image_paths=image_paths, agent_name=agent_name)

        self._pane_settings.setdefault(f"{machine_id}/{pane_id}", {}).update({
            **({"model": model} if model else {}),
            **({"effort": effort} if effort else {}),
            **({"speed": speed} if speed else {}),
            "permission": norm_permission,
        })
        if target_cwd:
            recents = list(self._ui_state["recent_dirs"].get(machine_id) or [])
            recents = [target_cwd] + [x for x in recents if x != target_cwd]
            self._ui_state["recent_dirs"][machine_id] = recents[:8]
            if worktree_branch.strip():
                self._ui_state["worktree_prefs"][f"{machine_id}:{target_cwd}"] = {
                    "enabled": True,
                    "last_branch": worktree_branch.strip(),
                }
            self._save_ui_state()

        await self.refresh_machine(machine_id)
        return created

    def _compose_prompt_with_images(self, text: str, image_paths: list[str] | None) -> str:
        imgs = [p.strip() for p in (image_paths or []) if isinstance(p, str) and p.strip()]
        if not imgs:
            return text
        lines = [text.strip()] if text.strip() else ["请查看以下图片附件："]
        lines.append("")
        for p in imgs:
            lines.append(f"附件图片路径: {p}")
        return "\n".join(lines)

    async def _fetch_live_pane(self, machine_id: str, pane_id: str) -> dict[str, Any] | None:
        """查询目标窗格最新实时元数据（同时兼容本机与 SSH）。"""
        client = self._client_for(machine_id)
        pane: dict[str, Any] | None = None
        try:
            result = await client.call("agent.list", {}, timeout=4.0)
            pane = next((row for row in result.get("agents", []) if isinstance(row, dict) and row.get("pane_id") == pane_id), None)
        except HerdrError:
            pane = None
        if not pane:
            await self.refresh_machine(machine_id, broadcast=False)
            pane = self._find_pane_meta(machine_id, pane_id)
        if not pane:
            return None
        pane = dict(pane)
        runner = str(pane.get("agent") or "").lower()
        if runner in ("codex", "agy") and not pane.get("agent_session") and pane.get("agent_status") in ("idle", "done"):
            # agent.list 不一定有钩子报告的 ID。续接只认当前窗格或其前台进程，禁止按同目录或标题猜测。
            current = (await client.call("pane.get", {"pane_id": pane_id}, timeout=3.0))["pane"]
            if current.get("terminal_id") != pane.get("terminal_id") or current.get("agent") != runner:
                raise HerdrError("pane_changed", "读取时目标窗格发生了变化")
            if current.get("agent_session"):
                pane["agent_session"] = current["agent_session"]
        if (runner == "agy" or (runner == "codex" and not pane.get("agent_session"))) and pane.get("agent_status") in ("idle", "done"):
            profile = await client.foreground_profile(pane_id, runner)
            if profile.get("id"):
                expected = (pane.get("agent_session") or {}).get("value")
                if expected and expected != profile["id"]:
                    raise HerdrError("pane_changed", "Agy 前台进程与当前会话不符，取消原位重启")
                pane["agent_session"] = {"agent": runner, "kind": "id", "value": profile["id"]}
                pane["launch_settings"] = profile
        return pane

    def _resolve_effective_settings(self, machine_id: str, pane_id: str, pane: dict[str, Any], runner: str) -> dict[str, str]:
        """在停止旧进程前收集当前窗格已生效的 model / effort / permission（本机与 SSH 统一合同）。"""
        q_key = f"{machine_id}/{pane_id}"
        cached = self._pane_settings.get(q_key, {})
        snap_pane = self._find_pane_meta(machine_id, pane_id) or {}
        model = str(cached.get("model") or pane.get("model") or snap_pane.get("model") or "").strip()
        effort = str(cached.get("effort") or pane.get("effort") or snap_pane.get("effort") or "").strip()
        speed = str(cached.get("speed") or pane.get("speed") or snap_pane.get("speed") or "").strip()
        raw_perm = str(cached.get("permission") or pane.get("permission") or snap_pane.get("permission") or "").strip()
        cfg = self.registry.get(machine_id)
        if cfg and cfg.transport == "local" and runner and (not model or not effort or not raw_perm or (runner == "codex" and not speed)):
            agent_sess = pane.get("agent_session") if isinstance(pane.get("agent_session"), dict) else snap_pane.get("agent_session")
            path = locate_local_transcript(
                runner,
                str((agent_sess or {}).get("kind") or ""),
                str((agent_sess or {}).get("value") or ""),
                str(pane.get("cwd") or snap_pane.get("cwd") or ""),
                pane_id=pane_id,
                herdr_session=cfg.session,
                terminal_title=str(pane.get("terminal_title") or snap_pane.get("terminal_title") or ""),
            )
            if path:
                meta = extract_session_meta(runner, path)
                if not model and meta.get("model"):
                    model = str(meta["model"])
                if not effort and meta.get("effort"):
                    effort = str(meta["effort"])
                if not speed and meta.get("speed"):
                    speed = meta["speed"]
                if not raw_perm and meta.get("permission"):
                    raw_perm = str(meta["permission"])
        launch: dict[str, str] = pane.get("launch_settings") or {}
        model = model or str(launch.get("model") or "")
        effort = effort or str(launch.get("effort") or "")
        if runner == "agy" and launch.get("permission"):
            raw_perm = launch["permission"]
        else:
            raw_perm = raw_perm or str(launch.get("permission") or "")
        permission = normalize_permission_mode(runner, raw_perm, strict=False) if raw_perm else default_permission_mode(runner)
        return {"model": model, "effort": effort, "speed": speed, "permission": permission}

    async def _stop_pane_agent_and_wait(self, client: LocalHerdrClient | RemoteHerdrClient, pane: dict[str, Any]) -> bool:
        """确认仍是原来的空闲窗格，保留用户草稿，等待旧进程退出才允许原位续接。"""
        pane_id = pane["pane_id"]
        agent = pane.get("agent")
        current = (await client.call("pane.get", {"pane_id": pane_id}, timeout=3.0))["pane"]
        if not agent or current.get("terminal_id") != pane.get("terminal_id") or current.get("agent") != agent:
            raise HerdrError("pane_changed", "目标窗格的 Agent 已变化，取消原位重启")
        if current.get("agent_status") not in ("idle", "done") or current.get("launch_pending"):
            raise HerdrError("agent_busy", "请等当前操作结束再重启")
        if pane.get("launch_settings"):
            profile = await client.foreground_profile(pane_id, agent)
            if profile.get("id") != pane["agent_session"]["value"]:
                raise HerdrError("pane_changed", "会话已变化，取消原位重启")
        elif current.get("agent_session") and current["agent_session"] != pane.get("agent_session"):
            raise HerdrError("pane_changed", "会话已变化，取消原位重启")
        visible = await client.call("pane.read", {"pane_id": pane_id, "source": "visible", "format": "ansi"}, timeout=3.0)
        if not has_empty_composer(agent, visible["read"]["text"]):
            raise HerdrError("input_in_use", "输入框中有草稿或菜单，取消原位重启")
        for key in ("esc", "ctrl+c", "ctrl+c"):
            await client.call("pane.send_keys", {"pane_id": pane_id, "keys": [key]}, timeout=3.0)
            await asyncio.sleep(0.2)
        for _ in range(16):
            await asyncio.sleep(0.32)
            snap = await client.snapshot()
            raw_agents = snap.get("agents")
            agents: list[Any] = raw_agents if isinstance(raw_agents, list) else []
            cur = next((a for a in agents if isinstance(a, dict) and a.get("pane_id") == pane_id), None)
            if not cur or not cur.get("agent"):
                return True
        return False

    async def _resume_pane(
        self, client: LocalHerdrClient | RemoteHerdrClient, pane: dict[str, Any], args: list[str],
    ) -> None:
        """在同一窗格续接。agent.start 可能早于 CLI 恢复历史，验证原 ID 后才提交设置。"""
        pane_id = pane["pane_id"]
        runner = pane["agent"]
        name = pane.get("name") or pane.get("agent_name") or _make_agent_name(runner)
        if not await self._stop_pane_agent_and_wait(client, pane):
            raise HerdrError("conflict", "原进程尚未退出，未启动第二个实例")
        await client.call(
            "agent.start",
            {"name": name, "kind": runner, "pane_id": pane_id, "args": args, "timeout_ms": 45_000},
            timeout=50.0,
        )
        if runner not in ("codex", "agy"):
            return
        expected = pane["agent_session"]["value"]
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            live = await self._fetch_live_pane(client.machine.id, pane_id)
            if live and live.get("agent") == runner and live.get("agent_status") in ("idle", "done"):
                actual = (live.get("agent_session") or {}).get("value")
                if actual == expected:
                    return
                if actual:
                    raise HerdrError("pane_changed", "Agent 已重启，但会话 ID 发生变化，请检查窗格")
            await asyncio.sleep(0.25)
        raise HerdrError("resume_unconfirmed", "Agent 已启动，尚未确认原会话就绪，请查看现场，避免重复重启")

    def _build_resume_args(
        self,
        runner: str,
        sess_val: str,
        *,
        model: str,
        effort: str,
        permission: str,
        speed: str = "",
        mcp_script_path: str = "",
    ) -> list[str]:
        base = build_launch_args(
            runner,
            model=model,
            effort=effort,
            permission=permission,
            speed=speed,
            mcp_script_path=mcp_script_path,
        )
        if not sess_val:
            return base
        if runner == "agy":
            return ["--conversation", sess_val, *base]
        if runner == "claude":
            return ["--resume", sess_val, *base]
        if runner == "codex":
            return ["resume", sess_val, *base]
        if runner == "opencode":
            return ["-s", sess_val, *base]
        return base

    def _schedule_pending_drain(self, machine_id: str, pane_id: str) -> None:
        """每个窗格只调度一次，等取得窗格锁后再检查首条指令及设置。"""
        if self._closed:
            return
        q_key = f"{machine_id}/{pane_id}"
        existing = self._pending_drain_tasks.get(q_key)
        if existing and not existing.done():
            return
        task = asyncio.create_task(self._drain_pending(machine_id, pane_id), name=f"herdr-drain-{q_key}")
        self._pending_drain_tasks[q_key] = task

    async def _drain_pending(self, machine_id: str, pane_id: str) -> None:
        q_key = f"{machine_id}/{pane_id}"
        try:
            lock = self._pane_locks.setdefault(q_key, asyncio.Lock())
            async with lock:
                if q_key in self._queued_prompts:
                    try:
                        await self._deliver_queued_prompt(machine_id, pane_id)
                    except Exception:
                        logger.warning("Herdr startup prompt failed for %s", q_key, exc_info=True)
                    return
                pending_model = self._pending_model_switches.get(q_key)
                pending_perm = self._pending_permission_switches.get(q_key)
                if pending_model is None and pending_perm is None:
                    return
                pane = await self._fetch_live_pane(machine_id, pane_id)
                if not pane:
                    self._pending_model_switches.pop(q_key, None)
                    self._pending_permission_switches.pop(q_key, None)
                    return
                status = str(pane.get("agent_status") or "")
                if status in ("working", "blocked"):
                    # 窗格重新进入忙碌态：保留队列完整，等待下次空闲再执行
                    return
                runner = str(pane.get("agent") or "").strip().lower()
                sess_info = pane.get("agent_session") if isinstance(pane.get("agent_session"), dict) else None
                sess_val = str((sess_info or {}).get("value") or "").strip()
                cur = self._resolve_effective_settings(machine_id, pane_id, pane, runner or "codex")
                target_model = pending_model[0] if pending_model else cur["model"]
                target_effort = pending_model[1] if pending_model else cur["effort"]
                target_perm = pending_perm if pending_perm is not None else cur["permission"]

                # 若同时排队了权限切换与模型切换，且支持原位重启，合并为一次重启避免二次中断
                if pending_perm is not None and runner in {"agy", "claude", "codex", "opencode"} and sess_val:
                    client = self._client_for(machine_id)
                    mcp_script = await self.ensure_machine_mcp_assets(machine_id) if (self._visual_renderer or self._design_bridge) else ""
                    args = self._build_resume_args(
                        runner,
                        sess_val,
                        model=target_model,
                        effort=target_effort,
                        permission=target_perm,
                        speed=cur["speed"],
                        mcp_script_path=mcp_script,
                    )
                    await self._resume_pane(client, pane, args)
                    self._pane_settings.setdefault(q_key, {}).update({"model": target_model, "effort": target_effort, "permission": target_perm})
                    self._pending_permission_switches.pop(q_key, None)
                    self._pending_model_switches.pop(q_key, None)
                    await self.refresh_machine(machine_id)
                    self._broadcast({
                        "type": "permission_changed",
                        "machine_id": machine_id,
                        "pane_id": pane_id,
                        "permission": target_perm,
                        "applied": True,
                    })
                    if pending_model is not None:
                        self._broadcast({
                            "type": "model_switched",
                            "machine_id": machine_id,
                            "pane_id": pane_id,
                            "model": target_model,
                            "effort": target_effort,
                        })
                    return

            # 分别执行剩余排队的模型或权限切换（各自获取锁并在成功后提交；遇到暂时忙碌保留预约）
            if pending_model is not None:
                try:
                    await self.set_session_model(machine_id, pane_id, pending_model[0], pending_model[1], queue_if_busy=False)
                    self._broadcast({"type": "model_switched", "machine_id": machine_id, "pane_id": pane_id, "model": pending_model[0], "effort": pending_model[1]})
                except HerdrError as exc:
                    if exc.code not in {"agent_busy", "model_switch_unavailable"}:
                        self._pending_model_switches.pop(q_key, None)
                        self._broadcast({"type": "switch_failed", "machine_id": machine_id, "pane_id": pane_id, "error": str(exc)})
            if pending_perm is not None:
                try:
                    res = await self.set_permission_mode(machine_id, pane_id, pending_perm, queue_if_busy=False)
                    if not res.get("applied") and not res.get("queued"):
                        self._pending_permission_switches.pop(q_key, None)
                except HerdrError as exc:
                    if exc.code not in {"agent_busy", "model_switch_unavailable"}:
                        self._pending_permission_switches.pop(q_key, None)
                        self._broadcast({"type": "switch_failed", "machine_id": machine_id, "pane_id": pane_id, "error": str(exc)})
        except asyncio.CancelledError:
            raise
        except HerdrError as exc:
            if exc.code == "agent_busy":
                return
            # 已发出的重启不能重放，尤其不能在会话被替换后向新进程重放。
            self._pending_permission_switches.pop(q_key, None)
            self._pending_model_switches.pop(q_key, None)
            self._broadcast({"type": "switch_failed", "machine_id": machine_id, "pane_id": pane_id, "error": str(exc)})
        except Exception as exc:
            logger.debug("Herdr switch failed", exc_info=True)
            self._broadcast({"type": "switch_failed", "machine_id": machine_id, "pane_id": pane_id, "error": str(exc)})
        finally:
            if self._pending_drain_tasks.get(q_key) is asyncio.current_task():
                self._pending_drain_tasks.pop(q_key, None)

    async def set_session_model(
        self, machine_id: str, pane_id: str, model: str, effort: str, *,
        queue_if_busy: bool = True, expected_agent: str = "",
    ) -> dict[str, Any]:
        client = self._client_for(machine_id)
        q_key = f"{machine_id}/{pane_id}"
        lock = self._pane_locks.setdefault(q_key, asyncio.Lock())
        async with lock:
            pane = await self._fetch_live_pane(machine_id, pane_id)
            if not pane:
                raise HerdrError("pane_not_found", f"未找到窗格 {machine_id}/{pane_id}")
            runner = str(pane.get("agent") or "").strip().lower()
            status = str(pane.get("agent_status") or "")

            if expected_agent:
                if runner != expected_agent:
                    raise HerdrError("pane_changed", "实际 Agent 与目标不符，请用 herdr_list 重新核对")
                if status not in ("idle", "done") or pane.get("launch_pending"):
                    raise HerdrError("agent_busy", "请等会话空闲后再切换设置")
                if not model and effort and runner == "codex":
                    sid = str((pane.get("agent_session") or {}).get("value") or "")
                    current = await self._codex_profile(client, pane_id, sid) if sid else {}
                    model = str(current.get("model") or "")
                    if not model:
                        raise HerdrError("bad_request", "无法确认当前型号，请显式提供 model")

            catalog = await self.model_catalog(machine_id, runner)
            models = catalog.get("models", [])
            match = next((row for row in models if isinstance(row, dict) and row.get("id") == model), None) if isinstance(models, list) else None
            if catalog.get("state") != "ready" or match is None:
                raise HerdrError("bad_request", "目标机器的实时目录中没有此模型")

            if runner == "codex":
                supported_effs = match.get("efforts", [])
                if effort and (effort not in _EFFORT or (isinstance(supported_effs, list) and supported_effs and effort not in supported_effs)):
                    raise HerdrError("bad_request", "目标模型不支持该推理强度")

            if status not in ("idle", "done", "unknown"):
                if queue_if_busy:
                    self._pending_model_switches[q_key] = (model, effort)
                    self._broadcast({"type": "model_queued", "machine_id": machine_id, "pane_id": pane_id, "model": model, "effort": effort})
                    return {"model": model, "effort": effort, "queued": True}
                raise HerdrError("model_switch_unavailable", "请等当前回复结束后再切换模型")

            cur_settings = self._resolve_effective_settings(machine_id, pane_id, pane, runner or "codex")

            if runner == "codex":
                if not pane.get("interactive_ready") and status not in ("idle", "done"):
                    raise HerdrError("model_switch_unavailable", "只有空闲的交互式 Codex 会话支持切换模型")
                actual_effort = await switch_model(client.call, pane_id, model, str(match["label"]), effort)
                self._pending_model_switches.pop(q_key, None)
                self._pane_settings.setdefault(q_key, {}).update({"model": model, "effort": actual_effort, "permission": cur_settings["permission"]})
                return {"model": model, "effort": actual_effort}

            if runner == "agy":
                sess_info = pane.get("agent_session") if isinstance(pane.get("agent_session"), dict) else None
                conv_id = str((sess_info or {}).get("value") or "").strip()
                if not conv_id:
                    raise HerdrError("model_switch_unavailable", "未能识别当前 Agy 会话 ID，无法原地续接换模型")
                resume_args = self._build_resume_args("agy", conv_id, model=model, effort=effort, permission=cur_settings["permission"])
                await self._resume_pane(client, pane, resume_args)
                self._pending_model_switches.pop(q_key, None)
                self._pane_settings.setdefault(q_key, {}).update({"model": model, "effort": effort, "permission": cur_settings["permission"]})
                await self.refresh_machine(machine_id)
                return {"model": model, "effort": effort}

            if runner == "claude":
                await client.call("pane.send_text", {"pane_id": pane_id, "text": f"/model {model}"}, timeout=5.0)
                await asyncio.sleep(0.12)
                await client.call("pane.send_keys", {"pane_id": pane_id, "keys": ["enter"]}, timeout=5.0)
                self._pending_model_switches.pop(q_key, None)
                self._pane_settings.setdefault(q_key, {}).update({"model": model, "effort": cur_settings["effort"], "permission": cur_settings["permission"]})
                await self.refresh_machine(machine_id)
                return {"model": model, "effort": ""}

            raise HerdrError("model_switch_unavailable", f"运行器 {runner or '未知'} 暂不支持在线切换模型")

    async def delegate_prompt(
        self, pane: dict[str, Any], text: str, prepare: Callable[[dict[str, Any]], Awaitable[Callable[[], None] | None]],
        *, when_busy: BusyMode = "reject",
    ) -> dict[str, Any]:
        """在同一窗格锁内核对收件人、挂载监听并投递，运行中必须显式指定模式。"""
        machine, pid = pane["machine_id"], pane["pane_id"]
        async with self._pane_locks.setdefault(f"{machine}/{pid}", asyncio.Lock()):
            # 等锁期间现场可能已经变化。新监听只能在这次确认之后替换旧监听。
            snap = await self.refresh_machine(machine, broadcast=False)
            if not snap["online"]:
                raise HerdrError("offline", snap["error"] or "机器离线")
            current = self._find_pane_meta(machine, pid)
            if not current or current["exited"] or not current["agent"]:
                raise HerdrError("no_agent", "目标窗格没有运行中的 Agent，未发送")
            if any(current[k] != pane[k] for k in ("terminal_id", "agent", "agent_name")):
                raise HerdrError("pane_changed", "窗格已变化，未发送。请用 herdr_list 重新确认")
            if current["agent_status"] == "blocked":
                raise HerdrError("agent_blocked", "请先用 herdr_answer 处理审批，未发送")
            if current["launch_pending"] or current["id"] in self._queued_prompts:
                raise HerdrError("not_ready", "Agent 仍在启动或等待首条指令，未发送")
            client = self._client_for(machine)
            if current["agent_status"] == "working":
                if when_busy == "reject":
                    raise HerdrError("agent_busy", "Agent 正在工作，未发送。用 herdr_follow 等待，或明确指定 when_busy")
                sender = WorkingDelivery(client, current)
                result = await sender.send(text, when_busy, await prepare(current))
                await self.refresh_machine(machine)
                return {**current, **result}
            if pane["agent_status"] == "working":
                raise HerdrError("turn_changed", "等待发送时当前任务已结束，未派发新任务，请先核对结果")
            if current["agent_status"] not in ("idle", "done"):
                raise HerdrError("not_ready", "Agent 尚未就绪，未发送。请用 herdr_read 查看现场")
            register = await prepare(current)
            visible = await client.call("pane.read", {"pane_id": pid, "source": "visible", "format": "ansi"}, timeout=4.0)
            screen = str(visible["read"]["text"])
            if is_startup_waiting_screen(screen):
                raise HerdrError("not_ready", "Agent 仍在启动，未发送")
            if not has_empty_composer(current["agent"], screen):
                raise HerdrError("input_in_use", "无法确认输入框为空，已保留草稿。请用 herdr_read(mode='screen') 查看")
            if register:
                register()
            # 由 Herdr 自己确认提交后的第一次状态变化。超时也不能盲目重发或回退到终端按键。
            params: dict[str, Any] = {
                "target": pid, "text": text,
                "wait": {"until": ["working", "blocked", "done", "idle"], "timeout_ms": 6500},
            }
            try:
                _ = await client.call("agent.prompt", params, timeout=10.0)
            except HerdrError as exc:
                if exc.code not in ("agent_prompt_stalled", "timeout"):
                    raise
                raise HerdrError(exc.code, "提交后未确认开始，请先用 herdr_read 检查，避免重复派发") from exc
            _ = await self.refresh_machine(machine)
            return {**current, "delivery": "direct"}

    async def send_prompt(
        self,
        machine_id: str,
        pane_id: str,
        text: str,
        image_paths: list[str] | None = None,
        agent_name: str = "",
    ) -> dict[str, Any]:
        lock = self._pane_locks.setdefault(f"{machine_id}/{pane_id}", asyncio.Lock())
        async with lock:
            return await self._send_prompt(machine_id, pane_id, text, image_paths, agent_name)

    async def _send_prompt(
        self, machine_id: str, pane_id: str, text: str, image_paths: list[str] | None, agent_name: str,
    ) -> dict[str, Any]:
        full_text = self._compose_prompt_with_images(text, image_paths)
        if not full_text.strip():
            raise HerdrError("bad_request", "发送内容不能为空")
        client = self._client_for(machine_id)
        target_name = agent_name.strip()
        pane = self._find_pane_meta(machine_id, pane_id)
        if not target_name:
            if not pane:
                await self.refresh_machine(machine_id, broadcast=False)
                pane = self._find_pane_meta(machine_id, pane_id)
            if not pane:
                raise HerdrError("pane_not_found", f"未找到窗格 {machine_id}/{pane_id}")
            if not str(pane.get("agent") or "").strip():
                raise HerdrError("bad_request", "当前窗格没有运行中的 Agent，已拒绝向普通 shell 发送对话内容")
            target_name = str(pane.get("agent_name") or "").strip()
        if target_name:
            try:
                res = await client.call("agent.prompt", {"target": target_name, "text": full_text}, timeout=15.0)
                await self.refresh_machine(machine_id)
                return res
            except HerdrError as exc:
                if "not an active named agent" not in str(exc) and "unknown variant" not in str(exc):
                    raise
                if pane and not str(pane.get("agent") or "").strip():
                    raise HerdrError("bad_request", "目标 Agent 已退出，已拒绝向普通 shell 键入文本") from exc
        await client.call("pane.send_text", {"pane_id": pane_id, "text": full_text}, timeout=10.0)
        await asyncio.sleep(0.15)
        res = await client.call("pane.send_keys", {"pane_id": pane_id, "keys": ["enter"]}, timeout=10.0)
        await self.refresh_machine(machine_id)
        return res

    def _find_pane_meta(self, machine_id: str, pane_id: str) -> dict[str, Any] | None:
        snap = self._snapshots.get(machine_id)
        if not snap:
            return None
        for proj in snap.get("projects", []):
            for sess in proj.get("sessions", []):
                if sess.get("pane_id") == pane_id:
                    return sess
        return None

    async def _chat_source(self, machine_id: str, pane: dict[str, Any]) -> tuple[str, str | None]:
        """读取和监听使用同一套会话定位，定位本身不触发队列、审批或设置更新。"""
        pane_id = pane["pane_id"]
        client = self._client_for(machine_id)
        agent = str(pane.get("agent") or "")
        sess_info = pane.get("agent_session") if isinstance(pane.get("agent_session"), dict) else None
        cwd = str(pane.get("cwd") or "")

        transcript_path: str | None = None
        ag = str((sess_info or {}).get("agent") or agent)
        kind = str((sess_info or {}).get("kind") or "id")
        val = str((sess_info or {}).get("value") or "")
        term_title = str(pane.get("terminal_title") or "")
        if val or (ag.lower() in {"agy", "codex"} and (cwd or pane_id or term_title)):
            ag_low = ag.lower()
            if val:
                cache_key = (machine_id, ag_low, val)
                cached = self._transcript_cache.get(cache_key)
                if cached and (isinstance(client, RemoteHerdrClient) or Path(cached).is_file()):
                    transcript_path = cached
                elif isinstance(client, RemoteHerdrClient):
                    transcript_path = await client.locate_transcript(
                        ag, kind, val, cwd, pane_id=pane_id, terminal_title=term_title
                    )
                else:
                    local_p = locate_local_transcript(ag, kind, val, cwd, pane_id=pane_id, terminal_title=term_title, herdr_session=client.machine.session)
                    transcript_path = str(local_p) if local_p else None
                if transcript_path:
                    self._transcript_cache[cache_key] = transcript_path
            else:
                pane_cache_key = (machine_id, ag_low, pane_id)
                now_mono = time.monotonic()
                cached_entry = self._pane_transcript_cache.get(pane_cache_key)
                if (
                    cached_entry
                    and now_mono - cached_entry[0] < 4.0
                    and (isinstance(client, RemoteHerdrClient) or Path(cached_entry[1]).is_file())
                ):
                    transcript_path = cached_entry[1]
                else:
                    since_ms, excluded_ids, has_cwd_rival = self._pane_discovery_context(
                        machine_id, pane_id, ag_low, cwd
                    )
                    if isinstance(client, RemoteHerdrClient):
                        transcript_path = await client.locate_transcript(
                            ag,
                            kind,
                            val,
                            cwd,
                            pane_id=pane_id,
                            terminal_title=term_title,
                            since_ms=since_ms,
                            excluded_ids=excluded_ids,
                            has_cwd_rival=has_cwd_rival,
                        )
                    else:
                        local_p = locate_local_transcript(
                            ag,
                            kind,
                            val,
                            cwd,
                            pane_id=pane_id,
                            herdr_session=client.machine.session,
                            terminal_title=term_title,
                            since_ms=since_ms,
                            excluded_ids=excluded_ids,
                            has_cwd_rival=has_cwd_rival,
                        )
                        transcript_path = str(local_p) if local_p else None
                    if transcript_path:
                        self._pane_transcript_cache[pane_cache_key] = (now_mono, transcript_path)
                    else:
                        self._pane_transcript_cache.pop(pane_cache_key, None)
            agent = ag or agent

        return agent, transcript_path

    async def get_chat(
        self,
        machine_id: str,
        pane_id: str,
        from_offset: int = 0,
        *,
        mode: str = "since",
        before: int = -1,
        limit: int = 60,
        watch: AgentWatch | None = None,
        compact: bool = False,
        cursor: str = "",
        expand: int = 0,
        detail: tuple[int, int, str] | None = None,
        through: int = 0,
    ) -> dict[str, Any]:
        if machine_id not in self._snapshots:
            await self.refresh_machine(machine_id, broadcast=False)
        pane = self._find_pane_meta(machine_id, pane_id)
        if not pane:
            await self.refresh_machine(machine_id, broadcast=False)
            pane = self._find_pane_meta(machine_id, pane_id)
        if not pane:
            raise HerdrError("pane_not_found", f"未找到窗格 {machine_id}/{pane_id}")

        client = self._client_for(machine_id)
        agent, transcript_path = await self._chat_source(machine_id, pane)
        status = str(pane.get("agent_status") or "unknown")
        if watch:
            if (
                watch.chat_offset is None or watch.chat_end is None or not transcript_path
                or (watch.baseline_terminal_id and watch.baseline_terminal_id != pane.get("terminal_id"))
                or hashlib.sha256(transcript_path.encode()).hexdigest() != watch.chat_source
            ):
                raise HerdrError("result_unavailable", "无法确认原会话及本次范围，请省略 watch_id 查看现场")
            from_offset, before = watch.chat_offset, watch.chat_end

        items: list[dict[str, Any]] = []
        start_offset = max(0, from_offset)
        next_offset = max(0, from_offset)
        has_older = False
        file_size = 0
        reset_stream = False
        next_cursor = ""
        q_key = f"{machine_id}/{pane_id}"
        settings = {} if watch or mode == "preview" else self._pane_settings.setdefault(q_key, {})

        async def _parse_data(data_bytes: bytes, pending_map: dict[str, dict[str, Any]],
                              lines: list[Record] | None = None) -> list[dict[str, Any]]:
            stream = pending_map.get("__agy_last_step__", {})
            waiting = stream.get("waiting")
            if not data_bytes and not lines and not waiting:
                return []
            local_path_obj = None if isinstance(client, RemoteHerdrClient) else (Path(transcript_path) if transcript_path else None)
            full_map_override: dict[int, dict[str, Any]] | None = None
            if agent.lower() == "agy" and transcript_path:
                trunc_steps = await asyncio.to_thread(agy_truncated_steps, data_bytes)
                if waiting:
                    # 副本在紧凑日志之后落盘。仅在副本变化时补查，避免每次 WS 心跳扫描全文件。
                    full_path = posixpath.join(posixpath.dirname(transcript_path), "transcript_full.jsonl")
                    mtime = await client.file_mtime(full_path)
                    if "full_mtime" not in stream or stream["full_mtime"] != mtime:
                        trunc_steps.extend(waiting)
                        stream["full_mtime"] = mtime
                    full_map_override = {}
                if not data_bytes and not trunc_steps:
                    return []
                if trunc_steps and isinstance(client, RemoteHerdrClient):
                    full_map_override = await client.read_agy_full_lines(transcript_path, trunc_steps)
                elif trunc_steps:
                    full_map_override = await asyncio.to_thread(load_agy_full_map, Path(transcript_path), set(trunc_steps))
            current = settings if before < 0 and not detail else None
            if lines is not None:
                parsed = await asyncio.to_thread(parse_display, agent, lines, pending_map, current, full_map_override)
            else:
                parsed = await asyncio.to_thread(parse_transcript_chunk, agent, data_bytes, pending_map,
                                                 local_path_obj, current, full_map_override)
            return enrich_items_for_ui(parsed)

        cached_tail: dict[str, Any] | None = None
        if transcript_path:
            key = f"{machine_id}/{pane_id}:{transcript_path}" + (":gui" if compact else "")
            use_tail = mode in ("tail", "preview") or before >= 0
            if compact and cursor and through and (detail or before >= 0):
                sample = await client.chat_block(transcript_path, offset=through, limit=0)
                if cursor != sample.get("cursor"):
                    raise HerdrError("conflict", "会话记录已变化")
            if detail:
                call, last, item_id = detail
                parts: list[bytes] = []
                for position in dict.fromkeys((call, last)):
                    sl = await client.read_file_slice(transcript_path, offset=position, limit=1)
                    parts.append(sl["data"])
                token = full_tool_output.set(True)
                try:
                    detail_pending: dict[str, dict[str, Any]] = {}
                    rows = await _parse_data(parts[0], detail_pending)
                    if len(parts) == 2:
                        await asyncio.to_thread(prepare_detail, agent, detail_pending, item_id, *parts)
                        rows = await _parse_data(parts[1], detail_pending)
                finally:
                    full_tool_output.reset(token)
                for row in rows:
                    if row["id"] == item_id and row.get("tool", {}).get("done"):
                        return {"items": [row]}
                raise HerdrError("conflict", "工具记录已变化")
            if compact and expand and before > 0 and cursor:
                probe = await client.chat_block(transcript_path, offset=before, limit=0)
                if probe.get("cursor") != cursor:
                    raise HerdrError("conflict", "会话记录已变化")
                cached = self._folded_pages.get((key, cursor, limit))
                if cached:
                    return {"items": fold_rows(cached, before, limit, cursor, expand), "cursor": cursor}
            cached_tail = self._chat_tails.get(key) if compact and mode == "tail" and before < 0 else None
            if cached_tail and cached_tail["limit"] == limit:
                probe = await client.chat_block(transcript_path, offset=cached_tail["end"], limit=0)
                if probe.get("cursor") != cached_tail["cursor"] or probe["size"] != cached_tail["end"]:
                    cached_tail = None
            else:
                cached_tail = None
            if cached_tail:
                start_offset = cached_tail["start"]
                has_older = start_offset > 0
                next_offset = file_size = cached_tail["end"]
                next_cursor = cached_tail["cursor"]
                items = cached_tail["items"]
                self._chat_tails.move_to_end(key)
            elif use_tail and not watch and mode != "preview":
                sl = await turn_page(client, transcript_path, agent, before, limit, compact)
                start_offset = sl["start_offset"]
                next_offset = sl["end_offset"]
                if compact and before >= 0 and before != next_offset:
                    raise HerdrError("conflict", "会话游标已失效")
                file_size = sl["size"]
                next_cursor = sl.get("cursor", "")
                has_older = sl["has_older"]
                temp_pending: dict[str, dict[str, Any]] = {}
                by_id: dict[str, dict[str, Any]] = {}
                async for lines in display_blocks(client, transcript_path, sl):
                    data = b"".join(line for _, _, line in lines) if not compact or agent == "agy" else b""
                    for row in await _parse_data(data, temp_pending, lines if compact else None):
                        by_id[row["id"]] = row
                    if compact:
                        prune_completed(temp_pending)
                items = list(by_id.values())
                if before < 0:
                    if compact:
                        temp_pending["__cursor__"] = {"value": next_cursor}
                    self._pending_tools[key] = temp_pending
                    if "__agy_last_step__" in temp_pending:
                        temp_pending["__agy_last_step__"]["offset"] = next_offset
            elif use_tail:
                # 工具预览与已封存的 watch 必须保留原始字节、摘要和范围校验。
                target_before = before if before >= 0 else -1
                win = max(256 * 1024, min(2 * 1024 * 1024, limit * 12 * 1024))
                chosen_sl: dict[str, Any] = {}
                chosen_items: list[dict[str, Any]] = []
                for _ in range(4):
                    temp_pending = {}
                    sl = await client.read_file_tail(transcript_path, before_offset=target_before, max_bytes=win)
                    if watch:
                        if not sl["exists"] or sl["end_offset"] != before:
                            raise HerdrError("result_unavailable", "委托对应的历史已缺失")
                        if sl["start_offset"] <= from_offset:
                            sl["data"] = sl["data"][from_offset - sl["start_offset"]:]
                            sl["start_offset"] = from_offset
                            sl["has_older"] = False
                    chosen_sl = sl
                    chosen_items = await _parse_data(sl.get("data") or b"", temp_pending)
                    if mode == "preview" or len(chosen_items) >= limit or not sl.get("has_older") or win >= 8 * 1024 * 1024:
                        break
                    win = min(8 * 1024 * 1024, win * 4)
                file_size = int(chosen_sl.get("size") or 0)
                start_offset = int(chosen_sl.get("start_offset") or 0)
                next_offset = int(chosen_sl.get("end_offset") or 0)
                has_older = bool(chosen_sl.get("has_older"))
                items = chosen_items
                if mode == "preview":
                    # 工具输出可能盖住本轮问题。只补用户输入，不改实时工具、会话设置或排队操作。
                    if has_older and agent in ("codex", "agy", "claude") and not any(i["kind"] == "user" for i in items):
                        raw = await client.task_inputs(transcript_path, agent, next_offset)
                        inputs = parse_transcript_chunk(agent, raw, {}, full_map_override={})
                        task = next((i for i in reversed(inputs) if i["kind"] == "user"), None)
                        if task:
                            items.insert(0, task)
                    return {"items": items, "settings": settings}
                if watch:
                    if before > from_offset and self._chat_stamp(chosen_sl["data"]) != watch.chat_stamp:
                        raise HerdrError("result_unavailable", "委托记录已变化或超出读取范围，请检查现场")
                    if watch.first_prompt:
                        # Codex 可能到第一条消息才创建日志。找不到原指令时不能回传其他轮次。
                        for i in range(len(items) - 1, -1, -1):
                            item = items[i]
                            if item["kind"] != "user":
                                continue
                            text = str(item.get("text") or "")
                            if prompt_digest(text) == watch.first_prompt or (
                                agent == "agy" and prompt_digest(text.removeprefix("/plan ")) == watch.first_prompt
                            ):
                                items, has_older = items[i:], False
                                break
                        else:
                            raise HerdrError("result_unavailable", "无法定位本轮首条指令，请检查现场")
                    return {"items": items, "offset": next_offset, "has_older": has_older}
            else:
                if from_offset <= 0:
                    self._pending_tools[key] = {}
                pending = self._pending_tools.setdefault(key, {})
                if compact:
                    sl = await client.chat_block(transcript_path, offset=from_offset)
                    next_cursor = sl.get("cursor", "")
                    if from_offset > sl["size"] or (cursor and cursor != sl.get("previous")):
                        settings.clear()
                        fresh = await self.get_chat(machine_id, pane_id, mode="tail", limit=limit, compact=True)
                        fresh["reset"] = True
                        return fresh
                else:
                    sl = await client.read_file_slice(transcript_path, offset=from_offset, limit=1024 * 1024)
                file_size = int(sl.get("size") or 0)
                if from_offset > file_size:
                    self._pending_tools[key] = {}
                    pending = self._pending_tools[key]
                    sl = await client.read_file_slice(transcript_path, offset=0, limit=1024 * 1024)
                    file_size = int(sl.get("size") or 0)
                    reset_stream = True
                start_offset = 0 if reset_stream else max(0, from_offset)
                next_offset = int(sl.get("offset") or 0)
                has_older = False
                if compact and sl["data"]:
                    # A FIFO has one owner. Concurrent followers reconstruct from
                    # their own cursor instead of racing the same mutable parser.
                    pending = self._pending_tools.pop(key, {})
                if compact and from_offset and sl["data"] and pending.get("__cursor__", {}).get("value") != sl.get("previous"):
                    # On reconnect or after another reader advanced, reconstruct the exact
                    # prefix for this cursor. In particular Agy's FIFO is destructive.
                    prior = await turn_page(client, transcript_path, agent, from_offset, 1, True)
                    pending = {}
                    async for lines in display_blocks(client, transcript_path, prior):
                        data = b"".join(line for _, _, line in lines) if agent == "agy" else b""
                        await _parse_data(data, pending, lines)
                items = await _parse_data(sl.get("data") or b"", pending, records(sl) if compact else None)
                if compact and (sl["data"] or not from_offset):
                    prune_completed(pending)
                    pending["__cursor__"] = {"value": next_cursor}
                    self._pending_tools[key] = pending
                if (stream := pending.get("__agy_last_step__")) is not None:
                    if stream.pop("rewound", False) and stream.get("offset") == from_offset:
                        # 旧分支可能比新分支长。整页替换让下游移除已经撤回的回答。
                        settings.clear()
                        fresh = await self.get_chat(machine_id, pane_id, mode="tail", limit=limit, compact=compact)
                        fresh["reset"] = True
                        return fresh
                    stream["offset"] = next_offset

        if mode == "preview":
            return {"items": [], "settings": {}}

        if compact and transcript_path and not cached_tail:
            items = preview_rows(items)
            if mode == "tail":
                folded = fold_rows(items, next_offset, limit, next_cursor, expand)
                if any("steps" in row for row in folded) and len(items) <= 4096:
                    cache_key = (key, next_cursor, limit)
                    self._folded_pages[cache_key] = items
                    self._folded_pages.move_to_end(cache_key)
                    if len(self._folded_pages) > 4:
                        self._folded_pages.popitem(last=False)
                items = folded
                # Cache only small immutable projections. Status and pending actions
                # are still resolved live. Agy may gain a late full transcript.
                if before < 0 and agent != "agy" and next_cursor and len(items) <= 128 and next_offset == file_size:
                    if len(json.dumps(items, ensure_ascii=False)) <= 128 * 1024:
                        self._chat_tails[key] = {"items": items, "limit": limit, "end": next_offset,
                                                 "start": start_offset, "cursor": next_cursor}
                        self._chat_tails.move_to_end(key)
                        if len(self._chat_tails) > 12:
                            self._chat_tails.popitem(last=False)

        # 读接口不直接 pop 队列，仅在空闲时触发单实例锁内排空
        if status in ("idle", "done") and (
            q_key in self._pending_model_switches or q_key in self._pending_permission_switches
        ):
            self._schedule_pending_drain(machine_id, pane_id)

        approval: dict[str, Any] | None = None
        if status == "blocked" or (not transcript_path and status != "working"):
            try:
                vis = await client.call("pane.read", {"pane_id": pane_id, "source": "visible", "format": "text"}, timeout=4.0)
                vis_text = str((vis.get("read") or {}).get("text") or "")
                approval = parse_blocked_screen(vis_text)
                if not approval and status == "blocked" and vis_text.strip():
                    # 防止 herdr 守护进程因 Codex 底部 warning/运行状态误报 blocked 而伪造无法解除的假确认卡
                    screen_state = classify_visible_screen(vis_text)
                    if screen_state == "working":
                        status = "working"
                        self._patch_snapshot_pane_status(machine_id, pane_id, "working")
                    elif screen_state == "idle":
                        status = "idle"
                        self._patch_snapshot_pane_status(machine_id, pane_id, "idle")
                        if q_key in self._queued_prompts:
                            self._schedule_pending_drain(machine_id, pane_id)
                    else:
                        approval = raw_fallback_prompt(vis_text)
            except HerdrError:
                approval = None

        pending_sw = self._pending_model_switches.get(q_key)
        pending_perm = self._pending_permission_switches.get(q_key)
        return {
            "pane": pane,
            "agent": agent,
            "status": status,
            "transcript_path": transcript_path,
            "cursor": next_cursor,
            "offset": next_offset,
            "start_offset": start_offset,
            "end_offset": next_offset,
            "has_older": has_older,
            "size": file_size,
            "reset": reset_stream,
            "items": items,
            "approval": approval,
            "settings": dict(settings),
            "pending_model": {"model": pending_sw[0], "effort": pending_sw[1]} if pending_sw else None,
            "pending_permission": pending_perm,
        }

    async def _select_checkboxes(
        self, client: LocalHerdrClient | RemoteHerdrClient, pane_id: str, prompt: dict[str, Any], numbers: list[int],
        *, write_in: bool,
    ) -> dict[str, Any]:
        """只在终端显示预期选择后才允许提交。若中途换题，绝不向新题发回车。"""
        keys, fingerprint, cursor = multiselect_keys(prompt, numbers, write_in=write_in)
        if not keys:
            return prompt
        _ = await client.call("pane.send_keys", {"pane_id": pane_id, "keys": keys}, timeout=5.0)
        deadline = time.monotonic() + 2.0
        while True:
            vis = await client.call("pane.read", {"pane_id": pane_id, "source": "visible", "format": "text"}, timeout=4.0)
            current = parse_blocked_screen(vis["read"]["text"])
            if current and current["fingerprint"] == fingerprint and current["cursor"] == cursor:
                return current
            if not current or current["question"] != prompt["question"] or time.monotonic() >= deadline:
                raise HerdrError("stale_prompt", "无法确认勾选结果，未发送提交键，请刷新核对")
            await asyncio.sleep(0.08)

    async def _deliver_queued_prompt(
        self, machine_id: str, pane_id: str, *, answered: str | None = None, new_watch: bool = False,
    ) -> dict[str, Any]:
        """调用方持有窗格锁。审批后短轮询，事件和读屏触发的补发只复核一次。"""
        try:
            return await self._wait_and_send_queued(machine_id, pane_id, answered)
        except Exception as exc:
            # 工具会撤销本次新挂的监听。若通过其他入口审批，则需要唤醒原委托。
            if not new_watch and f"{machine_id}/{pane_id}" not in self._queued_prompts:
                self.watches.fail_startup(machine_id, pane_id, str(exc))
            raise

    async def _wait_and_send_queued(
        self, machine_id: str, pane_id: str, answered: str | None,
    ) -> dict[str, Any]:
        key = f"{machine_id}/{pane_id}"
        queued = self._queued_prompts[key]
        text, images, name = queued
        client = self._client_for(machine_id)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _STARTUP_TIMEOUT
        while True:
            try:
                async with asyncio.timeout_at(deadline):
                    await self.refresh_machine(machine_id, broadcast=False)
            except TimeoutError:
                break
            if self._queued_prompts.get(key) is not queued:
                raise HerdrError("pane_changed", "窗格已变化，已停止补发首条指令")
            pane = self._find_pane_meta(machine_id, pane_id)
            online = self._snapshots.get(machine_id, {}).get("online")
            if online and (
                not pane or pane.get("exited") or not pane.get("agent")
                or pane.get("agent_status") == "exited" or pane.get("agent_name") not in ("", None, name)
            ):
                self._queued_prompts.pop(key)
                raise HerdrError("no_agent", "目标 Agent 已退出、退回 shell 或被替换，已取消排队指令，未发送")
            if online and pane:
                status = pane.get("agent_status")
                # 旧题可能还没从屏幕消失。换题则保留首条指令，等下一次审批。
                if status == "blocked" and (
                    answered is None or (pane.get("question_id") and pane["question_id"] != answered)
                    or loop.time() + _STARTUP_POLL >= deadline
                ):
                    return {"ok": True, "queued_prompt_sent": False, "note": "仍需审批，首条指令已保留，请核对新问题后继续回答。"}
                if status in ("idle", "done") and not pane.get("launch_pending") and pane.get("agent_name") == name:
                    # 只发给创建时命名的 Agent。禁止回退到 pane.send_text，避免在检查后退出时输入 shell。
                    params = {"target": name, "text": self._compose_prompt_with_images(text, images)}
                    retry = False
                    try:
                        await client.call("agent.prompt", params, timeout=15.0)
                    except HerdrError as exc:
                        if exc.code != "agent_not_ready":
                            raise
                        retry = True
                    finally:
                        # 仅在明确拒收时重试。超时、断线或取消时 RPC 可能已经送达。
                        if not retry and self._queued_prompts.get(key) is queued:
                            self._queued_prompts.pop(key)
                    if not retry:
                        await self.refresh_machine(machine_id)
                        return {"ok": True, "queued_prompt_sent": True}
            if answered is None:
                return {"ok": True, "queued_prompt_sent": False}
            if loop.time() >= deadline:
                break
            await asyncio.sleep(_STARTUP_POLL)
        if self._queued_prompts.get(key) is queued:
            self._queued_prompts.pop(key)
        raise HerdrError("startup_timeout", "等待 Agent 就绪超时。首条指令未发送，已撤销排队，请核对现场后用 herdr_send 派发。")

    async def answer_blocked(
        self,
        machine_id: str,
        pane_id: str,
        *,
        option: int | None = None,
        options: list[int] | None = None,
        text: str | None = None,
        cancel: bool = False,
        expected_fingerprint: str = "",
        before_answer: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        q_key = f"{machine_id}/{pane_id}"
        lock = self._pane_locks.setdefault(q_key, asyncio.Lock())
        async with lock:
            client = self._client_for(machine_id)
            vis = await client.call("pane.read", {"pane_id": pane_id, "source": "visible", "format": "text"}, timeout=4.0)
            vis_text = str((vis.get("read") or {}).get("text") or "")
            prompt = parse_blocked_screen(vis_text)
            if prompt and prompt["kind"] == "agy_approval" and not expected_fingerprint:
                raise HerdrError("bad_answer", "请先核对 Agy 子任务的命令并提供题目指纹")
            if options is not None:
                if option is not None or cancel or not expected_fingerprint:
                    raise HerdrError("bad_answer", "提交 options 需要题目指纹，不能混用单选或取消")
                if text is not None and not text.strip():
                    raise HerdrError("bad_answer", "自填项需要提供非空文本")
                if not prompt:
                    raise HerdrError("stale_prompt", "多选题已消失，请刷新核对")
            if not prompt:
                screen_state = classify_visible_screen(vis_text)
                if screen_state in ("working", "idle"):
                    self._patch_snapshot_pane_status(machine_id, pane_id, screen_state)
                    if cancel:
                        self._queued_prompts.pop(q_key, None)
                    elif q_key in self._queued_prompts:
                        if before_answer:
                            before_answer()
                        return await self._deliver_queued_prompt(
                            machine_id, pane_id, answered=expected_fingerprint, new_watch=before_answer is not None,
                        )
                    await self.refresh_machine(machine_id)
                    return {"ok": True, "resolved": screen_state}
                if expected_fingerprint:
                    raw_fp = raw_fallback_prompt(vis_text).get("fingerprint") if vis_text.strip() else ""
                    if raw_fp != expected_fingerprint:
                        raise HerdrError("stale_prompt", "屏幕上的确认内容已变化，请刷新后再确认")
                if cancel or option == 2:
                    steps: list[dict[str, Any]] = [{"keys": ["esc"]}]
                elif option == 1:
                    steps = [{"keys": ["enter"]}]
                elif text and option is None and (self._find_pane_meta(machine_id, pane_id) or {}).get("agent_status") == "blocked":
                    steps = [{"text": text}, {"keys": ["enter"]}]
                else:
                    raise HerdrError("no_prompt", "当前屏幕未检测到等待确认的选项")
            else:
                if expected_fingerprint and prompt.get("fingerprint") != expected_fingerprint:
                    raise HerdrError("stale_prompt", "屏幕上的确认内容已变化，请刷新后再确认")
                if option is None and options is None and text:
                    custom = [o["number"] for o in prompt["options"] if o.get("allows_text")]
                    if len(custom) == 1:
                        option = custom[0]
                try:
                    if options is not None:
                        prompt = await self._select_checkboxes(client, pane_id, prompt, options, write_in=text is not None)
                        if text is None:
                            steps = [{"keys": ["enter"]}]
                        else:
                            steps = build_answer_steps(prompt, option=prompt["cursor"] + 1, text=text)
                    else:
                        steps = build_answer_steps(prompt, option=option, text=text, cancel=cancel)
                except ValueError as exc:
                    raise HerdrError("bad_answer", str(exc)) from exc

            # 过期、无效或已经消失的问题都不能替换原监听。提交前挂载，避免漏掉快速回复。
            if before_answer:
                before_answer()
            for step in steps:
                if step.get("keys"):
                    await client.call("pane.send_keys", {"pane_id": pane_id, "keys": step["keys"]}, timeout=5.0)
                elif "text" in step:
                    if step.get("write_in"):
                        assert prompt is not None
                        current = await client.call("pane.read", {"pane_id": pane_id, "source": "visible", "format": "text"}, timeout=4.0)
                        if not agy_write_in_ready(current["read"]["text"], prompt):
                            raise HerdrError("stale_prompt", "未确认当前题目的空白自填框，未输入文本，请核对现场")
                    await client.call("pane.send_text", {"pane_id": pane_id, "text": step["text"]}, timeout=5.0)
                await asyncio.sleep(0.12)

            if cancel:
                self._queued_prompts.pop(q_key, None)
            elif q_key in self._queued_prompts:
                fingerprint = prompt["fingerprint"] if prompt else expected_fingerprint
                return await self._deliver_queued_prompt(
                    machine_id, pane_id, answered=fingerprint, new_watch=before_answer is not None,
                )
            await self.refresh_machine(machine_id)
            return {"ok": True}

    async def send_keys(self, machine_id: str, pane_id: str, keys: list[str]) -> dict[str, Any]:
        q_key = f"{machine_id}/{pane_id}"
        lock = self._pane_locks.setdefault(q_key, asyncio.Lock())
        async with lock:
            client = self._client_for(machine_id)
            res = await client.call("pane.send_keys", {"pane_id": pane_id, "keys": keys}, timeout=5.0)
            await self.refresh_machine(machine_id)
            return res

    async def visible_approval(self, machine_id: str, pane_id: str) -> dict[str, Any]:
        res = await self._client_for(machine_id).call(
            "pane.read", {"pane_id": pane_id, "source": "visible", "format": "text"}, timeout=4.0,
        )
        text = str((res.get("read") or {}).get("text") or "")
        return parse_blocked_screen(text) or raw_fallback_prompt(text)

    async def read_screen(self, machine_id: str, pane_id: str, lines: int = 120, fmt: str = "text") -> dict[str, Any]:
        client = self._client_for(machine_id)
        use_fmt = "ansi" if fmt == "ansi" else "text"
        res = await client.call(
            "pane.read",
            {"pane_id": pane_id, "source": "recent_unwrapped", "lines": lines, "format": use_fmt},
            timeout=5.0,
        )
        read = res.get("read") if isinstance(res.get("read"), dict) else {}
        return {
            "text": str((read or {}).get("text") or ""),
            "format": use_fmt,
            "revision": int((read or {}).get("revision") or 0),
            "truncated": bool((read or {}).get("truncated")),
        }

    async def create_shell_pane(
        self, machine_id: str, workspace_id: str = "", cwd: str = "", label: str = ""
    ) -> dict[str, Any]:
        """在指定机器与工作区新建纯 Shell 终端窗格（不启动 Agent），供右侧多终端工作台使用。"""
        client = self._client_for(machine_id)
        await client.ensure_server()
        ws_id = workspace_id.strip()
        target_cwd = cwd.strip()
        tab_label = label.strip() or "终端"
        if ws_id:
            params: dict[str, Any] = {"workspace_id": ws_id, "label": tab_label}
            if target_cwd:
                params["cwd"] = target_cwd
            res = await client.call("tab.create", params, timeout=12.0)
            pane_id = str((res.get("root_pane") or {}).get("pane_id") or "")
        else:
            params = {"cwd": target_cwd or "~", "label": tab_label}
            res = await client.call("workspace.create", params, timeout=12.0)
            ws_id = str((res.get("workspace") or {}).get("workspace_id") or "")
            pane_id = str((res.get("root_pane") or {}).get("pane_id") or "")
        if not pane_id:
            raise HerdrError("create_failed", "未能获取新建终端窗格 ID")
        await self.refresh_machine(machine_id)
        return {"machine_id": machine_id, "workspace_id": ws_id, "pane_id": pane_id, "title": tab_label}

    async def send_terminal_input(
        self, machine_id: str, pane_id: str, text: str = "", *, enter: bool = True
    ) -> dict[str, Any]:
        """向本机或远端终端窗格发送原始文本与可选回车，与审批/重启共用窗格串行锁防串线。"""
        q_key = f"{machine_id}/{pane_id}"
        lock = self._pane_locks.setdefault(q_key, asyncio.Lock())
        async with lock:
            pane = self._find_pane_meta(machine_id, pane_id)
            if not pane:
                await self.refresh_machine(machine_id, broadcast=False)
                pane = self._find_pane_meta(machine_id, pane_id)
            if not pane:
                raise HerdrError("pane_not_found", f"未找到终端窗格 {machine_id}/{pane_id}")
            client = self._client_for(machine_id)
            text_sent = False
            if text:
                await client.call("pane.send_text", {"pane_id": pane_id, "text": text}, timeout=8.0)
                text_sent = True
                if enter:
                    await asyncio.sleep(0.06)
            if enter:
                try:
                    await client.call("pane.send_keys", {"pane_id": pane_id, "keys": ["enter"]}, timeout=8.0)
                except HerdrError as exc:
                    if text_sent:
                        raise HerdrError("partial_send", f"文本已提交但回车发送失败：{exc}") from exc
                    raise
            return {"ok": True}

    async def proc_stats(self, machine_id: str) -> dict[str, Any]:
        """采集目标机器的窗格进程占用与系统内存概况，失败时静默降级为空。"""
        try:
            async with asyncio.timeout(4.0):
                res = await self._client_for(machine_id).proc_stats()
                return res if isinstance(res, dict) else {}
        except Exception:
            logger.debug("Herdr proc_stats failed for %s", machine_id, exc_info=True)
            return {}

    async def close_session(self, machine_id: str, pane_id: str, *, refresh: bool = True) -> dict[str, Any]:
        q_key = f"{machine_id}/{pane_id}"
        lock = self._pane_locks.setdefault(q_key, asyncio.Lock())
        async with lock:
            client = self._client_for(machine_id)
            res = await client.call("pane.close", {"pane_id": pane_id}, timeout=8.0)
        self._cleanup_pane_state(q_key)
        if refresh:
            await self.refresh_machine(machine_id)
        return res

    async def list_dirs(self, machine_id: str, path: str = "") -> dict[str, Any]:
        raw = await self._client_for(machine_id).list_dirs(path)
        cur = str(raw.get("path") or path or "/")
        raw_entries = raw.get("entries")
        entries: list[Any] = raw_entries if isinstance(raw_entries, list) else []
        dirs = [str(e["name"]) for e in entries if isinstance(e, dict) and e.get("name")]
        parent = str(Path(cur).parent) if cur and cur != "/" else "/"
        return {
            "path": cur,
            "parent": parent,
            "home": str(raw.get("home") or ""),
            "is_git_repo": bool(raw.get("is_git_repo", False)),
            "git_branch": str(raw.get("git_branch") or ""),
            "dirs": dirs,
            "entries": entries,
            "recent": list(self._ui_state["recent_dirs"].get(machine_id) or []),
        }

    async def list_commands(self, machine_id: str, agent: str, cwd: str = "", kind: str = "slash") -> dict[str, Any]:
        _ = machine_id
        return {"commands": discover_commands(agent, cwd, kind)}

    async def _validate_workspace_cwd(self, machine_id: str, cwd: str) -> str:
        """校验请求的 cwd 归属于目标机器当前已知的 Herdr 项目/工作区根目录，拒绝任意路径探查。"""
        raw = (cwd or "").strip()
        if not raw:
            raise HerdrError("bad_request", "缺少工作区路径 cwd")
        snap = self._snapshots.get(machine_id)
        if not isinstance(snap, dict) or not snap.get("online"):
            snap = await self.refresh_machine(machine_id, broadcast=False)
        allowed_roots: list[str] = []
        for proj in snap.get("projects") or []:
            pcwd = str(proj.get("cwd") or "").strip()
            if pcwd:
                allowed_roots.append(pcwd)
            for sess in proj.get("sessions") or []:
                scwd = str(sess.get("cwd") or "").strip()
                if scwd:
                    allowed_roots.append(scwd)
        for rdir in self._ui_state.get("recent_dirs", {}).get(machine_id) or []:
            if isinstance(rdir, str) and rdir.strip():
                allowed_roots.append(rdir.strip())

        cfg = self.registry.get(machine_id)
        if cfg and cfg.transport == "local":
            req_path = Path(raw).expanduser().resolve()
            for root_str in allowed_roots:
                try:
                    root_path = Path(root_str).expanduser().resolve()
                except OSError:
                    continue
                if req_path == root_path or root_path in req_path.parents:
                    return str(req_path)
        else:
            req_norm = posixpath.normpath(raw)
            for root_str in allowed_roots:
                root_norm = posixpath.normpath(root_str)
                if req_norm == root_norm or req_norm.startswith(root_norm.rstrip("/") + "/"):
                    return req_norm
        raise HerdrError("forbidden", "拒绝访问未在当前机器 Herdr 工作区中登记的目录")

    async def list_files(self, machine_id: str, cwd: str, query: str = "") -> dict[str, Any]:
        safe_cwd = await self._validate_workspace_cwd(machine_id, cwd)
        client = self._client_for(machine_id)
        return {"files": await client.list_files(safe_cwd, query=query, limit=50)}

    async def browse_workspace(
        self, machine_id: str, cwd: str, rel_dir: str = "", *, show_hidden: bool = False
    ) -> dict[str, Any]:
        safe_cwd = await self._validate_workspace_cwd(machine_id, cwd)
        return await self._client_for(machine_id).browse_workspace(safe_cwd, rel_dir, show_hidden=show_hidden)

    async def read_workspace_file(
        self, machine_id: str, cwd: str, rel_path: str, *, max_bytes: int = 262_144, commit: str = ""
    ) -> dict[str, Any]:
        safe_cwd = await self._validate_workspace_cwd(machine_id, cwd)
        return await self._client_for(machine_id).read_workspace_file(safe_cwd, rel_path, max_bytes=max_bytes, commit=commit)

    async def read_workspace_binary(self, machine_id: str, cwd: str, rel_path: str) -> tuple[bytes, str]:
        safe_cwd = await self._validate_workspace_cwd(machine_id, cwd)
        return await self._client_for(machine_id).read_workspace_binary(safe_cwd, rel_path)

    async def git_status(self, machine_id: str, cwd: str, scope: str = "wt") -> dict[str, Any]:
        safe_cwd = await self._validate_workspace_cwd(machine_id, cwd)
        return await self._client_for(machine_id).git_status(safe_cwd, scope=scope)

    async def git_diff(self, machine_id: str, cwd: str, path: str = "", commit: str = "") -> dict[str, Any]:
        safe_cwd = await self._validate_workspace_cwd(machine_id, cwd)
        return await self._client_for(machine_id).git_diff(safe_cwd, path=path, commit=commit)

    def set_pin(self, machine_id: str, pane_id: str, pinned: bool) -> dict[str, Any]:
        key = f"{machine_id}/{pane_id}"
        pins: list[str] = list(self._ui_state["pins"])
        if pinned and key not in pins:
            pins.insert(0, key)
        elif not pinned and key in pins:
            pins.remove(key)
        self._ui_state["pins"] = pins
        self._save_ui_state()
        self._broadcast({"type": "ui_state", "machine_id": machine_id, "pane_id": pane_id})
        return {"ok": True, "pinned": pinned}

    def set_mute(self, machine_id: str, pane_id: str, muted: bool) -> dict[str, Any]:
        key = f"{machine_id}/{pane_id}"
        mutes: list[str] = list(self._ui_state["mutes"])
        if muted and key not in mutes:
            mutes.append(key)
        elif not muted and key in mutes:
            mutes.remove(key)
        self._ui_state["mutes"] = mutes
        self._save_ui_state()
        self._broadcast({"type": "ui_state", "machine_id": machine_id, "pane_id": pane_id})
        return {"ok": True, "muted": muted}

    def rename_session(self, machine_id: str, pane_id: str, title: str) -> dict[str, Any]:
        key = f"{machine_id}/{pane_id}"
        clean = title.strip()[:120]
        if clean:
            self._ui_state["renames"][key] = clean
        else:
            self._ui_state["renames"].pop(key, None)
        self._save_ui_state()
        self._broadcast({"type": "ui_state", "machine_id": machine_id, "pane_id": pane_id})
        return {"ok": True, "title": clean}

    def archive_session(self, machine_id: str, pane_id: str, archived: bool, meta: dict[str, Any] | None = None) -> dict[str, Any]:
        key = f"{machine_id}/{pane_id}"
        if archived:
            pane = self._find_pane_meta(machine_id, pane_id) or {}
            self._ui_state["archived"][key] = {
                "machine_id": machine_id,
                "pane_id": pane_id,
                "title": str((meta or {}).get("title") or self._ui_state["renames"].get(key) or pane.get("title") or pane_id),
                "agent": str((meta or {}).get("agent") or pane.get("agent") or ""),
                "cwd": str((meta or {}).get("cwd") or pane.get("cwd") or ""),
                "archived_at_ms": int(time.time() * 1000),
            }
        else:
            self._ui_state["archived"].pop(key, None)
        self._save_ui_state()
        self._broadcast({"type": "ui_state", "machine_id": machine_id, "pane_id": pane_id})
        return {"ok": True, "archived": archived, "archived_count": len(self._ui_state["archived"])}

    def list_archived(self) -> dict[str, Any]:
        rows = sorted(
            self._ui_state["archived"].values(),
            key=lambda x: int(x.get("archived_at_ms") or 0),
            reverse=True,
        )
        return {"archived": rows, "items": rows}

    async def _codex_profile(
        self, client: LocalHerdrClient | RemoteHerdrClient, pane_id: str, session_id: str,
    ) -> dict[str, Any]:
        """按原会话 ID 读取 Codex 实际落盘的配置，避免把申请值当成生效值。"""
        if isinstance(client, RemoteHerdrClient):
            profiles = await client.session_metas([
                {"pane_id": pane_id, "agent": "codex", "kind": "id", "value": session_id},
            ])
            return profiles.get(pane_id, {})
        path = await asyncio.to_thread(locate_local_transcript, "codex", "id", session_id)
        return await asyncio.to_thread(extract_session_meta, "codex", path) if path else {}

    async def restart_session(self, machine_id: str, pane_id: str, *, speed: str = "") -> dict[str, Any]:
        """原位无损重启 Agent（锁内确认旧进程退出后再以原会话 ID 续接）。"""
        q_key = f"{machine_id}/{pane_id}"
        lock = self._pane_locks.setdefault(q_key, asyncio.Lock())
        async with lock:
            client = self._client_for(machine_id)
            pane = await self._fetch_live_pane(machine_id, pane_id)
            if not pane:
                raise HerdrError("pane_not_found", f"未找到窗格 {machine_id}/{pane_id}")
            runner = str(pane.get("agent") or "").strip().lower() or "codex"
            sess_info = pane.get("agent_session") if isinstance(pane.get("agent_session"), dict) else None
            sess_val = str((sess_info or {}).get("value") or "").strip()
            if not sess_val:
                raise HerdrError("conflict", "当前会话尚无落盘会话 ID，已取消原位重启以避免丢失上下文")
            cur = self._resolve_effective_settings(machine_id, pane_id, pane, runner)
            if speed:
                if pane.get("agent") != "codex":
                    raise HerdrError("bad_request", "速度调整只适用于 Codex")
                if pane.get("agent_status") not in {"idle", "done"} or pane.get("launch_pending"):
                    raise HerdrError("agent_busy", "请等会话空闲后再调整速度")
                current = await self._codex_profile(client, pane_id, sess_val)
                if not current.get("model") or not current.get("speed"):
                    raise HerdrError("conflict", "无法从原会话确认模型和速度，未重启")
                if speed == current["speed"]:
                    return {"ok": True, "pane_id": pane_id, "resumed": False, "speed": speed}
                cur["model"] = current["model"]
                cur["effort"] = current.get("effort") or cur["effort"]
                await self._check_codex_options(machine_id, cur["model"], speed, cur["effort"])
                cur["speed"] = current["speed"]

            mcp_script = await self.ensure_machine_mcp_assets(machine_id) if (self._visual_renderer or self._design_bridge) else ""
            args = self._build_resume_args(
                runner,
                sess_val,
                model=cur["model"],
                effort=cur["effort"],
                permission=cur["permission"],
                speed=speed or cur["speed"],
                mcp_script_path=mcp_script,
            )
            await self._resume_pane(client, pane, args)
            self._pane_settings.setdefault(q_key, {}).update(cur)
            if speed:
                deadline = time.monotonic() + 8
                while True:
                    live = await self._codex_profile(client, pane_id, sess_val)
                    if live.get("speed") == speed and live.get("model") == cur["model"]:
                        self._pane_settings[q_key]["speed"] = speed
                        break
                    if time.monotonic() >= deadline:
                        raise HerdrError("speed_unconfirmed", "已重启，未确认 Codex 采用所选速度，请检查现场，避免重复操作")
                    await asyncio.sleep(0.25)
            await self.refresh_machine(machine_id)
            return {"ok": True, "pane_id": pane_id, "resumed": True, **({"speed": speed} if speed else {})}

    async def compact_session(self, machine_id: str, pane_id: str) -> dict[str, Any]:
        return await self.send_prompt(machine_id, pane_id, "/compact")

    async def set_permission_mode(
        self, machine_id: str, pane_id: str, mode: str, *, queue_if_busy: bool = True
    ) -> dict[str, Any]:
        q_key = f"{machine_id}/{pane_id}"
        lock = self._pane_locks.setdefault(q_key, asyncio.Lock())
        async with lock:
            pane = await self._fetch_live_pane(machine_id, pane_id)
            if not pane:
                raise HerdrError("pane_not_found", f"未找到窗格 {machine_id}/{pane_id}")
            runner = str(pane.get("agent") or "").strip().lower() or "codex"
            try:
                clean = normalize_permission_mode(runner, mode, strict=True)
            except ValueError as exc:
                raise HerdrError("bad_request", str(exc)) from exc

            status = str(pane.get("agent_status") or "")
            if status in ("working", "blocked"):
                if queue_if_busy:
                    self._pending_permission_switches[q_key] = clean
                    self._broadcast({"type": "permission_queued", "machine_id": machine_id, "pane_id": pane_id, "permission": clean})
                    return {"ok": True, "permission": clean, "queued": True, "applied": False, "effective": "queued"}
                raise HerdrError("model_switch_unavailable", "请等当前回复结束后再切换审批模式")

            cur = self._resolve_effective_settings(machine_id, pane_id, pane, runner)
            sess_info = pane.get("agent_session") if isinstance(pane.get("agent_session"), dict) else None
            sess_val = str((sess_info or {}).get("value") or "").strip()

            if runner not in {"agy", "claude", "codex", "opencode"} or not sess_val:
                # 无法原位重启时不伪造已生效状态，保留当前真实有效模式
                self._pending_permission_switches.pop(q_key, None)
                return {
                    "ok": True,
                    "permission": cur["permission"],
                    "requested_permission": clean,
                    "queued": False,
                    "applied": False,
                    "effective": "unavailable",
                    "note": "当前会话尚无落盘会话 ID，无法原位重启切换权限模式；请先发送一轮对话或新建会话",
                }

            client = self._client_for(machine_id)
            mcp_script = await self.ensure_machine_mcp_assets(machine_id) if (self._visual_renderer or self._design_bridge) else ""
            args = self._build_resume_args(
                runner,
                sess_val,
                model=cur["model"],
                effort=cur["effort"],
                permission=clean,
                speed=cur["speed"],
                mcp_script_path=mcp_script,
            )
            await self._resume_pane(client, pane, args)
            # 仅在新进程成功启动后提交新模式，失败时保持原有显示状态不变
            self._pending_permission_switches.pop(q_key, None)
            self._pane_settings.setdefault(q_key, {}).update({
                "model": cur["model"],
                "effort": cur["effort"],
                "permission": clean,
            })
            await self.refresh_machine(machine_id)
            self._broadcast({
                "type": "permission_changed",
                "machine_id": machine_id,
                "pane_id": pane_id,
                "permission": clean,
                "applied": True,
            })
            return {
                "ok": True,
                "permission": clean,
                "queued": False,
                "applied": True,
                "effective": "live",
            }

    async def search_sessions(self, query: str) -> dict[str, Any]:
        """标题 + Transcript 尾窗正文全文搜索，返回命中片段。"""
        q = query.strip()
        if not q:
            return {"hits": []}
        q_low = q.lower()
        hits: list[dict[str, Any]] = []
        snap = await self.fleet_snapshot(refresh=False)
        for m in snap.get("machines", []):
            mid = str(m.get("id") or "")
            is_local = m.get("transport") == "local"
            for proj in m.get("projects", []):
                proj_cwd = str(proj.get("cwd") or "")
                for sess in proj.get("sessions", []):
                    pid = str(sess.get("pane_id") or "")
                    title = str(sess.get("title") or "")
                    snippet = ""
                    title_hit = q_low in title.lower() or q_low in str(proj.get("label") or "").lower()
                    if is_local and sess.get("agent"):
                        agent_sess = sess.get("agent_session") if isinstance(sess.get("agent_session"), dict) else None
                        sess_cwd = str(sess.get("cwd") or proj_cwd)
                        since_ms, excluded_ids, has_cwd_rival = self._pane_discovery_context(
                            mid, pid, str(sess.get("agent") or ""), sess_cwd
                        )
                        tp = locate_local_transcript(
                            str(sess.get("agent") or ""),
                            str((agent_sess or {}).get("kind") or ""),
                            str((agent_sess or {}).get("value") or ""),
                            sess_cwd,
                            pane_id=pid,
                            herdr_session=self._client_for(mid).machine.session,
                            terminal_title=str(sess.get("terminal_title") or ""),
                            since_ms=since_ms,
                            excluded_ids=excluded_ids,
                            has_cwd_rival=has_cwd_rival,
                        )
                        if tp:
                            snippet = search_transcript_snippet(tp, q)
                    if title_hit or snippet:
                        hits.append({
                            "key": f"{mid}/{pid}",
                            "machine_id": mid,
                            "machine_label": str(m.get("label") or mid),
                            "workspace_id": str(proj.get("workspace_id") or ""),
                            "project_label": str(proj.get("label") or ""),
                            "pane_id": pid,
                            "title": title or str(sess.get("agent") or pid),
                            "agent": str(sess.get("agent") or ""),
                            "title_hit": title_hit,
                            "snippet": snippet,
                            "match_field": "title" if title_hit else "content",
                        })
        return {"hits": hits}

    async def list_prs(self, machine_id: str, cwd: str) -> dict[str, Any]:
        """轻量探测当前 git 仓库的开放 PR 及 CI 状态（60s 缓存）。"""
        key = f"{machine_id}:{cwd}"
        now = time.monotonic()
        cached = self._pr_cache.get(key)
        if cached and now - cached[0] < 60.0:
            return {"prs": cached[1]}
        if machine_id != "local" or not cwd or not Path(cwd).is_dir():
            return {"prs": []}
        try:
            proc = await asyncio.create_subprocess_exec(
                "gh", "pr", "list", "--limit", "5", "--json", "number,title,state,headRefName,url,statusCheckRollup",
                cwd=cwd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            out, _ = await asyncio.wait_for(proc.communicate(), timeout=4.0)
            if proc.returncode != 0:
                self._pr_cache[key] = (now, [])
                return {"prs": []}
            raw = json.loads(out.decode("utf-8", errors="replace"))
            prs: list[dict[str, Any]] = []
            for row in raw if isinstance(raw, list) else []:
                checks = row.get("statusCheckRollup") or []
                failing = any(str(c.get("conclusion") or "").upper() in {"FAILURE", "ERROR", "TIMED_OUT"} for c in checks if isinstance(c, dict))
                pending = any(str(c.get("status") or "").upper() in {"IN_PROGRESS", "QUEUED", "PENDING"} for c in checks if isinstance(c, dict))
                prs.append({
                    "number": row.get("number"),
                    "title": str(row.get("title") or ""),
                    "branch": str(row.get("headRefName") or ""),
                    "url": str(row.get("url") or ""),
                    "ci": "fail" if failing else ("pending" if pending else "pass"),
                })
            self._pr_cache[key] = (now, prs)
            return {"prs": prs}
        except Exception:
            logger.debug("PR lookup failed", exc_info=True)
            self._pr_cache[key] = (now, [])
            return {"prs": []}

    async def mkdir(self, machine_id: str, parent: str, name: str) -> dict[str, Any]:
        return await self._client_for(machine_id).mkdir(parent, name)

    async def upload_image(self, machine_id: str, filename: str, data: bytes) -> dict[str, Any]:
        if not data or len(data) > MAX_UPLOAD_BYTES:
            raise HerdrError("bad_request", "图片为空或超过 20 MB 上限")
        ext = Path(filename).suffix.lower()
        if ext not in ALLOWED_IMAGE_EXTS:
            raise HerdrError("unsupported_media_type", f"仅支持图片格式: {', '.join(sorted(ALLOWED_IMAGE_EXTS))}")
        client = self._client_for(machine_id)
        saved = await client.write_upload(self.upload_root, filename, data)
        return {"path": saved, "machine_id": machine_id, "bytes": len(data)}

    async def read_image(self, machine_id: str, path: str) -> tuple[bytes, str]:
        ext = Path(path).suffix.lower()
        if ext not in ALLOWED_IMAGE_EXTS:
            raise HerdrError("forbidden", "仅允许读取图片文件")
        media = mimetypes.guess_type(path)[0] or "application/octet-stream"
        client = self._client_for(machine_id)
        if isinstance(client, RemoteHerdrClient):
            return await client.read_image(path), media
        target = Path(path).expanduser().resolve()
        allowed_roots = (Path.home().resolve(), self.data_root.resolve(), Path("/tmp").resolve())
        if not any(str(target).startswith(str(root) + "/") for root in allowed_roots):
            raise HerdrError("forbidden", "拒绝读取允许目录之外的图片")
        if not target.is_file() or target.stat().st_size > MAX_UPLOAD_BYTES:
            raise HerdrError("not_found", "图片不存在或过大")
        raw = target.read_bytes()
        if not is_valid_image_bytes(raw):
            raise HerdrError("forbidden", "文件内容不是有效图片")
        return raw, media

    async def _background_sync_mcp_assets(self, machine_id: str) -> None:
        try:
            await self.ensure_machine_mcp_assets(machine_id)
        except Exception:
            logger.debug("Background MCP sync failed", exc_info=True)
        finally:
            self._mcp_sync_tasks.pop(machine_id, None)

    async def ensure_machine_mcp_assets(self, machine_id: str, *, register_mcp: bool = True) -> str:
        """幂等向本机或 SSH 远端同步 mcp-server.py、受管 Skill 及 Agy/Codex MCP 配置。"""
        cached = self._mcp_script_by_machine.get(machine_id)
        if cached:
            return cached
        skill_dir = self._visual_renderer.skill_dir() if self._visual_renderer is not None else None
        skills = build_managed_skills(skill_dir)
        try:
            client = self._client_for(machine_id)
            if isinstance(client, RemoteHerdrClient):
                res = await asyncio.wait_for(
                    client.sync_agent_assets(
                        MCP_SERVER_SCRIPT,
                        skills,
                        register_mcp=register_mcp,
                        marker=MANAGED_SKILL_MARKER,
                    ),
                    timeout=15.0,
                )
            else:
                res = await asyncio.to_thread(sync_local_agent_assets, skills, register_mcp=register_mcp)
            script_path = str(res.get("script_path") or "")
            if script_path:
                self._mcp_script_by_machine[machine_id] = script_path
            return script_path
        except Exception:
            logger.debug("MCP asset sync failed", exc_info=True)
            if machine_id == "local":
                return str(default_mcp_script())
            return ""

    def _save_visual(self, *, machine_id: str, pane_id: str, title: str, summary: str, document: str) -> dict[str, Any]:
        """将通过预检的自包含 HTML 原子落盘为不可变记录（仅追加，不原位覆盖）。"""
        vid = secrets.token_hex(8)
        self.visuals_root.mkdir(parents=True, exist_ok=True)
        html_path = self.visuals_root / f"{vid}.html"
        meta_path = self.visuals_root / f"{vid}.json"
        meta = {
            "id": vid,
            "title": title,
            "summary": summary,
            "machine_id": machine_id,
            "pane_id": pane_id,
            "created_at": datetime.now(UTC).isoformat(),
            "size_bytes": len(document.encode("utf-8")),
        }
        tmp_html = html_path.with_suffix(".html.tmp")
        tmp_html.write_text(document, encoding="utf-8")
        tmp_html.replace(html_path)
        tmp_meta = meta_path.with_suffix(".json.tmp")
        tmp_meta.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp_meta.replace(meta_path)
        return meta

    def read_visual(self, visual_id: str) -> dict[str, Any]:
        vid = visual_id.strip().lower()
        if not _VISUAL_ID_RE.match(vid):
            raise HerdrError("bad_request", "无效的可视化 ID")
        html_path = self.visuals_root / f"{vid}.html"
        meta_path = self.visuals_root / f"{vid}.json"
        if not html_path.is_file():
            raise HerdrError("not_found", f"可视化文档不存在: {vid}")
        meta: dict[str, Any] = {"id": vid, "title": "交互图", "summary": ""}
        if meta_path.is_file():
            try:
                loaded = json.loads(meta_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    meta.update(loaded)
            except (OSError, json.JSONDecodeError):
                pass
        meta["html"] = html_path.read_text(encoding="utf-8", errors="replace")
        return meta

    async def publish_workspace_html_to_design(
        self,
        machine_id: str,
        pane_id: str,
        cwd: str,
        rel_path: str,
        *,
        title: str = "",
        import_layers: bool = False,
    ) -> dict[str, Any]:
        """将工作区（本机或 SSH 远端）的 HTML 文件发布到该窗格对应的 Design 画布。"""
        bridge = self._design_bridge
        if bridge is None:
            raise HerdrError("bad_request", "Design 插件未启用，无法发布到设计工作台")
        file_res = await self.read_workspace_file(machine_id, cwd, rel_path, max_bytes=2 * 1024 * 1024)
        if file_res.get("is_binary"):
            raise HerdrError("bad_request", "目标文件不是文本 HTML")
        if file_res.get("truncated"):
            raise HerdrError("too_large", "HTML 文件超出读取上限且已被截断，请缩小体积或由 Agent 调用 design_show_html 发布")
        html = str(file_res.get("text") or "")
        if not html.strip():
            raise HerdrError("bad_request", "HTML 文件为空")
        design_session = herdr_design_session_id(machine_id, pane_id)
        turn_id = f"herdr:{secrets.token_hex(6)}"
        res = await bridge.publish_html(
            design_session,
            turn_id,
            source=str(file_res.get("path") or rel_path),
            title=title.strip() or Path(rel_path).stem,
            html=html,
            import_layers=import_layers,
        )
        if not res.get("ok"):
            raise HerdrError("bad_request", str(res.get("error") or "发布网页预览失败"))
        return {"session": design_session, **res}

    async def handle_mcp_rpc(self, machine_id: str, op: str, params: dict[str, Any]) -> dict[str, Any]:
        """处理来自本机或 SSH 远端 mcp-server.py 的工具清单与工具调用。"""
        if op == "mcp_list":
            tools: list[dict[str, Any]] = []
            if self._visual_renderer is not None:
                tools.append(
                    {
                        "name": "render_visual",
                        "description": (
                            "在当前 Akashic Herdr 会话中直接渲染可交互图表、架构图、流程图或参数模拟。"
                            "支持内联 style/script、SVG、Canvas、window.ak 图表库与纸张主题 token；"
                            "交互按钮可调用 window.sendPrompt('...') 向当前会话继续提问。"
                        ),
                        "inputSchema": self._visual_renderer.schema(),
                    }
                )
            if self._design_bridge is not None:
                for spec in self._design_bridge.tool_specs():
                    tools.append(
                        {
                            "name": spec.name,
                            "description": spec.description,
                            "inputSchema": dict(spec.parameters),
                        }
                    )
            return {"tools": tools}

        if op != "mcp_call":
            raise HerdrError("bad_request", f"未知 MCP 操作: {op}")

        name = str(params.get("name") or "").strip()
        raw_args = params.get("arguments")
        args: dict[str, Any] = dict(raw_args) if isinstance(raw_args, dict) else {}
        pane_id = str(params.get("pane_id") or "").strip()
        # 始终由服务端基于已认证的 machine_id 与 pane_id 派生 Design 会话，不接受调用方任意指定跨会话 ID。
        design_session = herdr_design_session_id(machine_id, pane_id)
        turn_id = f"herdr:{secrets.token_hex(6)}"

        if name == "render_visual":
            renderer = self._visual_renderer
            if renderer is None:
                return {"content": [{"type": "text", "text": "Visuals 插件未启用"}], "isError": True}
            rendered = await renderer.render(
                title=str(args.get("title") or ""),
                summary=str(args.get("summary") or ""),
                html=str(args.get("html") or ""),
                draft=bool(args.get("draft", False)),
            )
            if not rendered.ok:
                return {"content": [{"type": "text", "text": rendered.error or "可视化渲染失败"}], "isError": True}
            content: list[dict[str, Any]] = []
            if rendered.draft:
                content.append(
                    {
                        "type": "text",
                        "text": (
                            f"### 草稿：{rendered.title}\n\n草稿没有展示给用户。附图是 720px 宽的渲染截图；"
                            "检查后改好省略 draft 即可正式发布到会话流中。"
                        ),
                    }
                )
            else:
                meta = await asyncio.to_thread(
                    self._save_visual,
                    machine_id=machine_id,
                    pane_id=pane_id,
                    title=rendered.title,
                    summary=rendered.summary,
                    document=rendered.document,
                )
                vid = str(meta["id"])
                self._broadcast(
                    {
                        "type": "visual_published",
                        "machine_id": machine_id,
                        "pane_id": pane_id,
                        "visual": meta,
                    }
                )
                content.append(
                    {
                        "type": "text",
                        "text": (
                            f"### {rendered.title}\n\n{rendered.summary}\n\n"
                            f"[akashic-visual:{vid}]\n\n"
                            "交互图已显示在当前 Herdr 会话中，正文不要复述图里已有的数字和标签，只补充图外的含义。"
                            "不要为改善外观再次发布，否则用户会看到两张图。"
                        ),
                    }
                )
            if rendered.screenshot:
                content.append(
                    {
                        "type": "image",
                        "data": base64.b64encode(rendered.screenshot).decode("ascii"),
                        "mimeType": "image/png",
                    }
                )
            return {"content": content, "isError": False}

        if name == "design_show_html":
            bridge = self._design_bridge
            if bridge is None:
                return {"content": [{"type": "text", "text": "Design 插件未启用"}], "isError": True}
            html_content = str(args.get("_html_content") or "")
            source_path = str(args.get("_source_path") or args.get("path") or "preview.html")
            title = str(args.get("_resolved_title") or args.get("title") or Path(source_path).stem)
            import_layers = bool(args.get("import_layers", False))
            if not html_content:
                raw_path = str(args.get("path") or "").strip()
                if not raw_path:
                    return {"content": [{"type": "text", "text": "缺少 path 或 HTML 内容"}], "isError": True}
                cwd = str(params.get("cwd") or "")
                try:
                    file_res = await self.read_workspace_file(machine_id, cwd, raw_path, max_bytes=2 * 1024 * 1024)
                    html_content = str(file_res.get("text") or "")
                except Exception as exc:
                    logger.debug("Herdr HTML read failed", exc_info=True)
                    return {"content": [{"type": "text", "text": f"读取 HTML 失败：{exc}"}], "isError": True}
            res = await bridge.publish_html(
                design_session,
                turn_id,
                source=source_path,
                title=title,
                html=html_content,
                import_layers=import_layers,
            )
            if not res.get("ok"):
                return {"content": [{"type": "text", "text": str(res.get("error") or "发布网页预览失败")}], "isError": True}
            document = res.get("document")
            doc = document if isinstance(document, dict) else {}
            doc_id = str(doc.get("id") or "")
            doc_name = str(doc.get("name") or title)
            view = str(res.get("view") or "preview")
            created = bool(res.get("created"))
            lines = [
                f"已{'发布' if created else '更新'}“{doc_name}”（{source_path}，文档 {doc_id}）。",
                str(res.get("note") or "用户的右侧“设计”标签里可以查看预览。"),
                f"[akashic-design:{design_session}:{doc_id}:{view}]",
            ]
            inlined = args.get("_inlined")
            missing = args.get("_missing")
            if isinstance(inlined, list) and inlined:
                lines.append("已内联：" + "、".join(dict.fromkeys(str(x) for x in inlined)))
            if isinstance(missing, list) and missing:
                lines.append("没找到、保留原引用：" + "、".join(dict.fromkeys(str(x) for x in missing)))
            return {"content": [{"type": "text", "text": "\n".join(lines)}], "isError": False}

        if name.startswith("design_"):
            bridge = self._design_bridge
            if bridge is None:
                return {"content": [{"type": "text", "text": "Design 插件未启用"}], "isError": True}
            res = await bridge.call_tool(design_session, turn_id, name, args)
            if res.get("ok") is not True:
                return {"content": [{"type": "text", "text": str(res.get("error") or "设计工具执行失败")}], "isError": True}
            text = json.dumps(res.get("result"), ensure_ascii=False)
            if len(text) > _MAX_DESIGN_RESULT_CHARS:
                text = text[:_MAX_DESIGN_RESULT_CHARS] + f"…（结果共 {len(text)} 字符，已截断；请缩小查询范围）"
            return {"content": [{"type": "text", "text": text}], "isError": False}

        return {"content": [{"type": "text", "text": f"未知工具：{name}"}], "isError": True}

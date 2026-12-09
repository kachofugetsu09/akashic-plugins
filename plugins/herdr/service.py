"""Herdr 多机器编排服务：聚合拓扑、增量 Transcript 读取、审批应答与图片上传回读。"""
from __future__ import annotations

import asyncio
import json
import mimetypes
import os
import re
import secrets
import time
from pathlib import Path
from typing import Any

from .adapters import (
    HARNESS_CATALOG,
    build_launch_args,
    extract_session_meta,
    is_generic_pane_title,
    locate_local_transcript,
    parse_transcript_chunk,
)
from .blocked import build_answer_steps, parse_blocked_screen
from .client import LocalHerdrClient
from .codex_model import _EFFORT, switch_model
from .machines import MachineRegistry, default_local_machine
from .protocol import HerdrError, is_valid_image_bytes, normalize_snapshot
from .remote_bridge import RemoteHerdrClient

ALLOWED_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}
MAX_UPLOAD_BYTES = 20 * 1024 * 1024


def _make_agent_name(kind: str) -> str:
    prefix = re.sub(r"[^a-z0-9]", "", kind.lower())[:10] or "agent"
    return f"{prefix}-{secrets.token_hex(3)}"


class HerdrService:
    """统一管理本机与远端多机器 Herdr 生命周期、状态缓存与 Transcript 增量读取。"""

    def __init__(self, data_root: Path, local_session: str = "default", local_socket: str = "") -> None:
        self.data_root = data_root
        self.upload_root = data_root / "uploads"
        self.registry = MachineRegistry(data_root, default_local_machine(local_session, local_socket))
        self._clients: dict[str, LocalHerdrClient | RemoteHerdrClient] = {}
        self._snapshots: dict[str, dict[str, Any]] = {}
        self._watchers: dict[str, tuple[asyncio.Event, asyncio.Task[None]]] = {}
        self._subscribers: set[asyncio.Queue[dict[str, Any]]] = set()
        self._pending_tools: dict[str, dict[str, dict[str, Any]]] = {}
        self._queued_prompts: dict[str, tuple[str, list[str] | None, str]] = {}
        self._transcript_cache: dict[tuple[str, str, str], str] = {}
        self._pane_settings: dict[str, dict[str, str]] = {}
        self._catalog_cache: dict[tuple[str, str], tuple[float, dict[str, object]]] = {}
        self._catalog_inflight: dict[tuple[str, str], asyncio.Task[dict[str, object]]] = {}
        self._warmed_machines: set[str] = set()
        self._pane_locks: dict[str, asyncio.Lock] = {}
        self._host_streams: tuple[Any, Any] | None = None
        self._closed = False
        self._load_catalog_disk_cache()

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
            new_client = RemoteHerdrClient(
                cfg,
                host_streams=self._host_streams,
                local_on_host=use_host_local,
            )
        self._clients[machine_id] = new_client
        return new_client

    async def start(self) -> None:
        for cfg in self.registry.list():
            self._ensure_watcher(cfg.id)

    async def close(self) -> None:
        self._closed = True
        for task in list(self._catalog_inflight.values()):
            task.cancel()
        self._catalog_inflight.clear()
        for stop, task in list(self._watchers.values()):
            stop.set()
            task.cancel()
        self._watchers.clear()
        for client in list(self._clients.values()):
            if isinstance(client, RemoteHerdrClient):
                await client.close()
        self._clients.clear()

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

    async def _watch_machine(self, machine_id: str, stop: asyncio.Event) -> None:
        backoff = 1.0
        while not stop.is_set() and not self._closed:
            cfg = self.registry.get(machine_id)
            if not cfg:
                break
            try:
                await self.refresh_machine(machine_id)
                backoff = 1.0
                client = self._client_for(machine_id)

                async def on_event(ev: dict[str, Any]) -> None:
                    await self.refresh_machine(machine_id)
                    self._broadcast({"type": "event", "machine_id": machine_id, "event": ev.get("event")})

                await client.subscribe(on_event, stop)
            except asyncio.CancelledError:
                break
            except Exception as exc:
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
                except asyncio.TimeoutError:
                    backoff = min(15.0, backoff * 1.8)

    async def refresh_machine(self, machine_id: str, *, broadcast: bool = True) -> dict[str, Any]:
        cfg = self.registry.get(machine_id)
        if not cfg:
            raise HerdrError("not_found", f"未知机器: {machine_id}")
        client = self._client_for(machine_id)
        try:
            raw = await client.snapshot()
            snap = normalize_snapshot(cfg, raw)
        except Exception as exc:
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
        self._snapshots[machine_id] = snap
        if broadcast and snap != prev:
            self._broadcast({"type": "snapshot", "machine_id": machine_id})
        return snap

    async def fleet_snapshot(self, refresh: bool = False) -> dict[str, Any]:
        machines: list[dict[str, Any]] = []
        blocked_count = 0
        working_count = 0
        for cfg in self.registry.list():
            if refresh or cfg.id not in self._snapshots:
                snap = await self.refresh_machine(cfg.id)
            else:
                snap = self._snapshots[cfg.id]
            machines.append(snap)
            for proj in snap.get("projects", []):
                proj_cwd = str(proj.get("cwd") or "")
                for sess in proj.get("sessions", []):
                    st = sess.get("agent_status")
                    if st == "blocked":
                        blocked_count += 1
                    elif st == "working":
                        working_count += 1
                    pid = str(sess.get("pane_id") or "")
                    agent_sess = sess.get("agent_session") if isinstance(sess.get("agent_session"), dict) else None
                    agent = str(sess.get("agent") or "")
                    if not agent and agent_sess and agent_sess.get("agent"):
                        agent = str(agent_sess["agent"])
                        sess["agent"] = agent
                    cached_cfg = self._pane_settings.get(f"{cfg.id}/{pid}")
                    if cached_cfg:
                        if cached_cfg.get("model"):
                            sess["model"] = cached_cfg["model"]
                        if cached_cfg.get("effort"):
                            sess["effort"] = cached_cfg["effort"]
                    if cfg.transport == "local" and agent:
                        path = locate_local_transcript(
                            agent,
                            str(agent_sess.get("kind") or "") if agent_sess else "",
                            str(agent_sess.get("value") or "") if agent_sess else "",
                            str(sess.get("cwd") or proj_cwd),
                            pane_id=pid,
                        )
                        if path:
                            meta = extract_session_meta(agent, path)
                            raw_title = str(sess.get("title") or "")
                            if meta.get("title") and is_generic_pane_title(raw_title):
                                sess["raw_title"] = raw_title
                                sess["title"] = meta["title"]
                            if meta.get("model") and not sess.get("model"):
                                sess["model"] = meta["model"]
                            if meta.get("effort") and not sess.get("effort"):
                                sess["effort"] = meta["effort"]
            if snap.get("online") and cfg.id not in self._warmed_machines and not self._closed:
                self._warmed_machines.add(cfg.id)
                for kind in ("codex", "agy", "claude"):
                    self._schedule_catalog_fetch(cfg.id, kind)
        return {
            "machines": machines,
            "harnesses": list(HARNESS_CATALOG),
            "blocked_count": blocked_count,
            "working_count": working_count,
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
        await self._stop_watcher(cfg.id)
        self._ensure_watcher(cfg.id)
        return await self.refresh_machine(cfg.id)

    async def remove_machine(self, machine_id: str) -> None:
        self.registry.remove(machine_id)
        await self._stop_watcher(machine_id)
        prefix = f"{machine_id}/"
        for key in [k for k in self._pending_tools if k.startswith(prefix)]:
            self._pending_tools.pop(key, None)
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
        permission: str = "ask",
        title: str = "",
        prompt: str = "",
        image_paths: list[str] | None = None,
    ) -> dict[str, Any]:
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

        agent_name = _make_agent_name(agent_kind)
        launch_args = build_launch_args(agent_kind, model=model, effort=effort, permission=permission)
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

        if prompt.strip() or image_paths:
            if blocked_on_start:
                self._queued_prompts[f"{machine_id}/{pane_id}"] = (prompt, image_paths, agent_name)
            else:
                await self.send_prompt(machine_id, pane_id, prompt, image_paths=image_paths, agent_name=agent_name)

        await self.refresh_machine(machine_id)
        return {
            "machine_id": machine_id,
            "workspace_id": ws_id,
            "pane_id": pane_id,
            "agent": agent_kind,
            "agent_name": agent_name,
            "blocked_on_start": blocked_on_start,
        }

    def _compose_prompt_with_images(self, text: str, image_paths: list[str] | None) -> str:
        imgs = [p.strip() for p in (image_paths or []) if isinstance(p, str) and p.strip()]
        if not imgs:
            return text
        lines = [text.strip()] if text.strip() else ["请查看以下图片附件："]
        lines.append("")
        for p in imgs:
            lines.append(f"附件图片路径: {p}")
        return "\n".join(lines)

    async def set_session_model(self, machine_id: str, pane_id: str, model: str, effort: str) -> dict[str, Any]:
        client = self._client_for(machine_id)
        q_key = f"{machine_id}/{pane_id}"
        lock = self._pane_locks.setdefault(q_key, asyncio.Lock())
        async with lock:
            result = await client.call("agent.list", {}, timeout=4.0)
            pane = next((row for row in result.get("agents", []) if row.get("pane_id") == pane_id), None)
            if not pane:
                await self.refresh_machine(machine_id, broadcast=False)
                pane = self._find_pane_meta(machine_id, pane_id)
            if not pane:
                raise HerdrError("pane_not_found", f"未找到窗格 {machine_id}/{pane_id}")
            runner = str(pane.get("agent") or "").strip().lower()
            status = str(pane.get("agent_status") or "")
            if status not in ("idle", "done", "unknown"):
                raise HerdrError("model_switch_unavailable", "请等当前回复结束后再切换模型")

            catalog = await self.model_catalog(machine_id, runner)
            models = catalog.get("models", [])
            match = next((row for row in models if isinstance(row, dict) and row.get("id") == model), None) if isinstance(models, list) else None
            if catalog.get("state") != "ready" or match is None:
                raise HerdrError("bad_request", "目标机器的实时目录中没有此模型")

            if runner == "codex":
                supported_effs = match.get("efforts", [])
                if effort and (effort not in _EFFORT or (isinstance(supported_effs, list) and supported_effs and effort not in supported_effs)):
                    raise HerdrError("bad_request", "目标模型不支持该推理强度")
                if not pane.get("interactive_ready") and status not in ("idle", "done"):
                    raise HerdrError("model_switch_unavailable", "只有空闲的交互式 Codex 会话支持切换模型")
                actual_effort = await switch_model(client.call, pane_id, model, str(match["label"]), effort)
                self._pane_settings.setdefault(q_key, {}).update({"model": model, "effort": actual_effort})
                return {"model": model, "effort": actual_effort}

            if runner == "agy":
                sess_info = pane.get("agent_session") if isinstance(pane.get("agent_session"), dict) else None
                conv_id = str((sess_info or {}).get("value") or "").strip()
                if not conv_id:
                    raise HerdrError("model_switch_unavailable", "未能识别当前 Agy 会话 ID，无法原地续接换模型")
                # 按 Alma restart-agent 方式退出当前 agy TUI 并以 --conversation <id> --model <m> 原地续接。
                await client.call("pane.send_keys", {"pane_id": pane_id, "keys": ["esc"]}, timeout=3.0)
                await asyncio.sleep(0.15)
                await client.call("pane.send_keys", {"pane_id": pane_id, "keys": ["ctrl+c"]}, timeout=3.0)
                await asyncio.sleep(0.25)
                await client.call("pane.send_keys", {"pane_id": pane_id, "keys": ["ctrl+c"]}, timeout=3.0)
                for _ in range(15):
                    await asyncio.sleep(0.35)
                    snap = await client.snapshot()
                    raw_agents = snap.get("agents")
                    agents = raw_agents if isinstance(raw_agents, list) else []
                    cur = next((a for a in agents if isinstance(a, dict) and a.get("pane_id") == pane_id), None)
                    if not cur or not cur.get("agent"):
                        break
                agent_name = str(pane.get("name") or pane.get("agent_name") or _make_agent_name("agy"))
                resume_args = ["--conversation", conv_id, "--model", model]
                if effort in {"low", "medium", "high", "xhigh", "max"}:
                    resume_args.extend(["--effort", effort])
                await client.call(
                    "agent.start",
                    {"name": agent_name, "kind": "agy", "pane_id": pane_id, "args": resume_args, "timeout_ms": 45_000},
                    timeout=50.0,
                )
                self._pane_settings.setdefault(q_key, {}).update({"model": model, "effort": effort})
                await self.refresh_machine(machine_id)
                return {"model": model, "effort": effort}

            if runner == "claude":
                await client.call("pane.send_text", {"pane_id": pane_id, "text": f"/model {model}"}, timeout=5.0)
                await asyncio.sleep(0.12)
                await client.call("pane.send_keys", {"pane_id": pane_id, "keys": ["enter"]}, timeout=5.0)
                self._pane_settings.setdefault(q_key, {}).update({"model": model, "effort": ""})
                await self.refresh_machine(machine_id)
                return {"model": model, "effort": ""}

            raise HerdrError("model_switch_unavailable", f"运行器 {runner or '未知'} 暂不支持在线切换模型")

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

    async def get_chat(self, machine_id: str, pane_id: str, from_offset: int = 0) -> dict[str, Any]:
        if machine_id not in self._snapshots:
            await self.refresh_machine(machine_id, broadcast=False)
        pane = self._find_pane_meta(machine_id, pane_id)
        if not pane:
            await self.refresh_machine(machine_id, broadcast=False)
            pane = self._find_pane_meta(machine_id, pane_id)
        if not pane:
            raise HerdrError("pane_not_found", f"未找到窗格 {machine_id}/{pane_id}")

        client = self._client_for(machine_id)
        agent = str(pane.get("agent") or "")
        status = str(pane.get("agent_status") or "unknown")
        sess_info = pane.get("agent_session") if isinstance(pane.get("agent_session"), dict) else None
        cwd = str(pane.get("cwd") or "")

        transcript_path: str | None = None
        ag = str((sess_info or {}).get("agent") or agent)
        kind = str((sess_info or {}).get("kind") or "id")
        val = str((sess_info or {}).get("value") or "")
        if val or (ag.lower() in {"agy", "codex"} and (cwd or pane_id)):
            cache_key = (machine_id, ag.lower(), val or f"pane:{pane_id}")
            cached = self._transcript_cache.get(cache_key)
            if cached and (isinstance(client, RemoteHerdrClient) or Path(cached).is_file()):
                transcript_path = cached
            elif isinstance(client, RemoteHerdrClient):
                transcript_path = await client.locate_transcript(ag, kind, val, cwd, pane_id=pane_id)
            else:
                local_p = locate_local_transcript(ag, kind, val, cwd, pane_id=pane_id)
                transcript_path = str(local_p) if local_p else None
            if transcript_path:
                self._transcript_cache[cache_key] = transcript_path
            agent = ag or agent

        items: list[dict[str, Any]] = []
        next_offset = from_offset
        file_size = 0
        reset_stream = False
        q_key = f"{machine_id}/{pane_id}"
        settings = self._pane_settings.setdefault(q_key, {})

        if transcript_path:
            key = f"{machine_id}/{pane_id}:{transcript_path}"
            if from_offset <= 0:
                self._pending_tools[key] = {}
            pending = self._pending_tools.setdefault(key, {})
            sl = await client.read_file_slice(transcript_path, offset=from_offset, limit=1024 * 1024)
            file_size = int(sl.get("size") or 0)
            if from_offset > file_size:
                # 切换到新的或被截断的 Transcript 文件时自动从头重读。
                self._pending_tools[key] = {}
                pending = self._pending_tools[key]
                sl = await client.read_file_slice(transcript_path, offset=0, limit=1024 * 1024)
                file_size = int(sl.get("size") or 0)
                reset_stream = True
            next_offset = int(sl.get("offset") or 0)
            data = sl.get("data") or b""
            if data:
                local_path_obj = None if isinstance(client, RemoteHerdrClient) else Path(transcript_path)
                full_map_override: dict[int, dict[str, Any]] | None = None
                if agent.lower() == "agy" and isinstance(client, RemoteHerdrClient) and b"truncated_fields" in data:
                    trunc_steps: list[int] = []
                    for raw_ln in data.splitlines():
                        if b"truncated_fields" not in raw_ln:
                            continue
                        try:
                            obj = json.loads(raw_ln.decode("utf-8", errors="replace"))
                            if isinstance(obj, dict) and obj.get("truncated_fields") and isinstance(obj.get("step_index"), int):
                                trunc_steps.append(obj["step_index"])
                        except json.JSONDecodeError:
                            continue
                    if trunc_steps:
                        full_map_override = await client.read_agy_full_lines(transcript_path, trunc_steps)
                items = parse_transcript_chunk(
                    agent,
                    data,
                    pending,
                    local_path_obj,
                    settings=settings,
                    full_map_override=full_map_override,
                )

        approval: dict[str, Any] | None = None
        if status == "blocked" or (not transcript_path and status != "working"):
            try:
                vis = await client.call("pane.read", {"pane_id": pane_id, "source": "visible", "format": "text"}, timeout=4.0)
                vis_text = str((vis.get("read") or {}).get("text") or "")
                approval = parse_blocked_screen(vis_text)
                if not approval and status == "blocked" and vis_text.strip():
                    approval = {
                        "kind": "raw",
                        "question": "远端 Agent 正在等待交互确认",
                        "context": "\n".join(vis_text.strip().splitlines()[-12:]),
                        "options": [
                            {"number": 1, "label": "确认 (Enter)", "selected": True, "checked": None},
                            {"number": 2, "label": "取消 (Esc)", "selected": False, "checked": None},
                        ],
                        "hints": "",
                        "cursor": 0,
                    }
            except HerdrError:
                approval = None

        return {
            "pane": pane,
            "agent": agent,
            "status": status,
            "transcript_path": transcript_path,
            "offset": next_offset,
            "size": file_size,
            "reset": reset_stream,
            "items": items,
            "approval": approval,
            "settings": dict(settings),
        }

    async def answer_blocked(
        self,
        machine_id: str,
        pane_id: str,
        *,
        option: int | None = None,
        text: str | None = None,
        cancel: bool = False,
        expected_fingerprint: str = "",
    ) -> dict[str, Any]:
        q_key = f"{machine_id}/{pane_id}"
        lock = self._pane_locks.setdefault(q_key, asyncio.Lock())
        async with lock:
            client = self._client_for(machine_id)
            vis = await client.call("pane.read", {"pane_id": pane_id, "source": "visible", "format": "text"}, timeout=4.0)
            vis_text = str((vis.get("read") or {}).get("text") or "")
            prompt = parse_blocked_screen(vis_text)
            if expected_fingerprint:
                if not prompt or prompt.get("fingerprint") != expected_fingerprint:
                    raise HerdrError("stale_prompt", "屏幕上的确认内容已变化，请刷新后再确认")
            if not prompt:
                if cancel:
                    steps: list[dict[str, Any]] = [{"keys": ["esc"]}]
                else:
                    raise HerdrError("no_prompt", "当前屏幕未检测到等待确认的选项")
            else:
                try:
                    steps = build_answer_steps(prompt, option=option, text=text, cancel=cancel)
                except ValueError as exc:
                    raise HerdrError("bad_answer", str(exc)) from exc

            for step in steps:
                if "keys" in step and step["keys"]:
                    await client.call("pane.send_keys", {"pane_id": pane_id, "keys": step["keys"]}, timeout=5.0)
                elif "text" in step:
                    await client.call("pane.send_text", {"pane_id": pane_id, "text": step["text"]}, timeout=5.0)
                await asyncio.sleep(0.12)

            if cancel:
                self._queued_prompts.pop(q_key, None)
            elif q_key in self._queued_prompts:
                await asyncio.sleep(1.8)
                try:
                    vis2 = await client.call("pane.read", {"pane_id": pane_id, "source": "visible", "format": "text"}, timeout=4.0)
                    still_blocked = bool(parse_blocked_screen(str((vis2.get("read") or {}).get("text") or "")))
                except HerdrError:
                    still_blocked = True
                if not still_blocked:
                    q_prompt, q_imgs, q_agent_name = self._queued_prompts.pop(q_key)
                    await self._send_prompt(machine_id, pane_id, q_prompt, q_imgs, q_agent_name)
            await self.refresh_machine(machine_id)
            return {"ok": True}

    async def send_keys(self, machine_id: str, pane_id: str, keys: list[str]) -> dict[str, Any]:
        client = self._client_for(machine_id)
        res = await client.call("pane.send_keys", {"pane_id": pane_id, "keys": keys}, timeout=5.0)
        await self.refresh_machine(machine_id)
        return res

    async def read_screen(self, machine_id: str, pane_id: str, lines: int = 120) -> dict[str, Any]:
        client = self._client_for(machine_id)
        res = await client.call("pane.read", {"pane_id": pane_id, "source": "recent_unwrapped", "lines": lines, "format": "text"}, timeout=5.0)
        return {"text": str((res.get("read") or {}).get("text") or "")}

    async def close_session(self, machine_id: str, pane_id: str) -> dict[str, Any]:
        client = self._client_for(machine_id)
        res = await client.call("pane.close", {"pane_id": pane_id}, timeout=8.0)
        q_key = f"{machine_id}/{pane_id}"
        self._queued_prompts.pop(q_key, None)
        self._pane_locks.pop(q_key, None)
        for key in [k for k in self._pending_tools if k.startswith(q_key + ":")]:
            self._pending_tools.pop(key, None)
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
            "dirs": dirs,
            "entries": entries,
        }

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

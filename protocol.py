"""Herdr Socket Protocol v19 常量、错误类型与多机快照标准化。"""
from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

MAX_LINE_BYTES = 32 * 1024 * 1024
PANE_MENTION = re.compile(r"(?<![a-zA-Z0-9_@])@herdr:[a-z0-9_-]+:[a-z0-9_-]+-[a-f0-9]{12}(?![a-zA-Z0-9_-])")


def pane_mention(pane: dict[str, Any]) -> str:
    """提及绑定当前终端和 Agent。改标题不改变收件人，复用窗格号不能接收旧提及。"""
    if pane.get("exited") or not pane.get("terminal_id") or not pane.get("agent_name") or not pane.get("agent"):
        return ""
    identity = json.dumps([pane["pane_id"], pane["terminal_id"], pane["agent_name"]])
    suffix = hashlib.sha256(identity.encode()).hexdigest()[:12]
    return f"@herdr:{pane['machine_id']}:{pane['agent']}-{suffix}"


def is_valid_image_bytes(data: bytes) -> bool:
    """校验常见图片魔数，防止带图片后缀的非图片文件被当作图片字节回显。"""
    if len(data) < 12:
        return False
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return True
    if data.startswith(b"\xff\xd8\xff"):
        return True
    if data.startswith((b"GIF87a", b"GIF89a")):
        return True
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return True
    return data.startswith(b"BM")

EVENT_KINDS: tuple[str, ...] = (
    "workspace.created",
    "workspace.updated",
    "workspace.metadata_updated",
    "workspace.renamed",
    "workspace.moved",
    "workspace.reordered",
    "workspace.closed",
    "workspace.focused",
    "worktree.created",
    "worktree.opened",
    "worktree.removed",
    "tab.created",
    "tab.closed",
    "tab.focused",
    "tab.renamed",
    "tab.moved",
    "pane.created",
    "pane.closed",
    "pane.updated",
    "pane.focused",
    "pane.moved",
    "pane.exited",
    "pane.agent_detected",
    "layout.updated",
)

# 需按 pane_id 逐窗格订阅的事件（herdr 0.8+ 不接受无 pane_id 的全局订阅）
PANE_EVENT_KINDS: tuple[str, ...] = ("pane.agent_status_changed",)

# 窗格拓扑变化事件：触发重订阅以覆盖新建/销毁窗格的 pane_id
PANE_TOPOLOGY_EVENTS: frozenset[str] = frozenset({
    "pane.created",
    "pane.closed",
    "pane.exited",
    "pane.agent_detected",
    "workspace.closed",
    "tab.closed",
})


_TOPOLOGY_NAMES = frozenset(k.replace(".", "_") for k in PANE_TOPOLOGY_EVENTS)


def is_pane_topology_event(event_name: str) -> bool:
    return event_name.replace(".", "_") in _TOPOLOGY_NAMES


def extract_snapshot_topology_ids(raw_snapshot: dict[str, Any]) -> tuple[set[str], set[str], set[str]]:
    """从 herdr snapshot 提取当前 pane/workspace/tab ID 集合，用于过滤重放事件。"""
    pane_ids = set(extract_snapshot_pane_ids(raw_snapshot))
    ws_ids: set[str] = set()
    tab_ids: set[str] = set()
    for ws in raw_snapshot.get("workspaces") or []:
        if isinstance(ws, dict):
            wid = ws.get("workspace_id")
            if isinstance(wid, str) and wid.strip():
                ws_ids.add(wid.strip())
            for tab in ws.get("tabs") or []:
                if isinstance(tab, dict):
                    tid = tab.get("tab_id")
                    if isinstance(tid, str) and tid.strip():
                        tab_ids.add(tid.strip())
    for tab in raw_snapshot.get("tabs") or []:
        if isinstance(tab, dict):
            tid = tab.get("tab_id")
            if isinstance(tid, str) and tid.strip():
                tab_ids.add(tid.strip())
    return pane_ids, ws_ids, tab_ids


def is_topology_resubscribe_candidate(
    event: dict[str, Any],
    subscribed_panes: set[str],
    subscribed_ws: set[str],
    subscribed_tabs: set[str],
) -> bool:
    """判断拓扑事件是否可能改变当前订阅窗格集合，避免 herdr 0.8.0 重放导致重订阅死循环。"""
    name = event.get("event")
    if not isinstance(name, str) or not is_pane_topology_event(name):
        return False
    kind = name.replace(".", "_")
    raw_data = event.get("data")
    data: dict[str, Any] = raw_data if isinstance(raw_data, dict) else {}
    raw_pane = data.get("pane")
    pane_obj: dict[str, Any] = raw_pane if isinstance(raw_pane, dict) else {}
    raw_ws = data.get("workspace")
    ws_obj: dict[str, Any] = raw_ws if isinstance(raw_ws, dict) else {}
    raw_tab = data.get("tab")
    tab_obj: dict[str, Any] = raw_tab if isinstance(raw_tab, dict) else {}
    pid = str(data.get("pane_id") or pane_obj.get("pane_id") or "").strip()
    wid = str(data.get("workspace_id") or ws_obj.get("workspace_id") or "").strip()
    tid = str(data.get("tab_id") or tab_obj.get("tab_id") or "").strip()
    if kind in {"pane_created", "pane_agent_detected"}:
        return not (pid and pid in subscribed_panes)
    if kind in {"pane_closed", "pane_exited"}:
        return not (pid and pid not in subscribed_panes)
    if kind == "workspace_closed":
        return not (wid and wid not in subscribed_ws)
    if kind == "tab_closed":
        return not (tid and tid not in subscribed_tabs)
    return True


def extract_snapshot_pane_ids(raw_snapshot: dict[str, Any]) -> list[str]:
    """从 herdr snapshot 原始响应中提取全部去重有序 pane_id。"""
    seen: set[str] = set()
    pane_ids: list[str] = []

    def _add(pid: Any) -> None:
        if isinstance(pid, str):
            clean = pid.strip()
            if clean and clean not in seen:
                seen.add(clean)
                pane_ids.append(clean)

    for ag in raw_snapshot.get("agents") or []:
        if isinstance(ag, dict):
            _add(ag.get("pane_id"))
    for pane in raw_snapshot.get("panes") or []:
        if isinstance(pane, dict):
            _add(pane.get("pane_id"))
    for ws in raw_snapshot.get("workspaces") or []:
        if not isinstance(ws, dict):
            continue
        for tab in ws.get("tabs") or []:
            if not isinstance(tab, dict):
                continue
            for pane in tab.get("panes") or []:
                if isinstance(pane, dict):
                    _add(pane.get("pane_id"))
    return pane_ids


def build_event_subscriptions(pane_ids: list[str] | tuple[str, ...] = ()) -> list[dict[str, str]]:
    """构造 events.subscribe 所需的全局 + 逐窗格订阅列表。"""
    subs: list[dict[str, str]] = [{"type": kind} for kind in EVENT_KINDS]
    for pid in pane_ids:
        clean = pid.strip() if isinstance(pid, str) else ""
        if not clean:
            continue
        for kind in PANE_EVENT_KINDS:
            subs.append({"type": kind, "pane_id": clean})
    return subs


class HerdrError(Exception):
    """Herdr 调用或桥接失败。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class HerdrUnavailableError(HerdrError):
    """目标机器的 Herdr 服务不可达或已关闭。"""

    def __init__(self, message: str) -> None:
        super().__init__("herdr_unavailable", message)


class HerdrTimeoutError(HerdrError):
    """Herdr 请求超时。"""

    def __init__(self, message: str) -> None:
        super().__init__("timeout", message)


@dataclass(frozen=True)
class MachineConfig:
    """单台机器的连接配置；local 表示本机，ssh 表示远端主机。"""

    id: str
    label: str
    transport: str = "local"  # "local" | "ssh"
    ssh_target: str = ""
    session: str = "default"
    socket_path: str = ""
    herdr_bin: str = ""


def resolve_local_socket(session: str = "default", explicit: str = "") -> Path:
    """按 Herdr 约定解析本机 Unix socket 路径。"""
    if explicit:
        return Path(explicit).expanduser()
    env_sock = os.environ.get("HERDR_SOCKET_PATH", "").strip()
    if env_sock and session == "default":
        return Path(env_sock).expanduser()
    cfg_root = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "herdr"
    if not session or session == "default":
        return cfg_root / "herdr.sock"
    return cfg_root / "sessions" / session / "herdr.sock"


_TERM_TITLE_SPINNER_RE = re.compile(r"^[✳⠐⠂⠈⠁⠄⠠⢀⡀⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏•·\s]+")
_SHELL_PROMPT_TITLE_RE = re.compile(r"^[A-Za-z0-9._-]+@[A-Za-z0-9._-]+:\s*")
_GENERIC_TERM_TITLES = frozenset({"zsh", "bash", "fish", "sh", "tmux", "codex", "claude", "agy", "node", "python", "python3"})


def clean_terminal_title(raw: str) -> str:
    """从 Herdr terminal_title(_stripped) 提取可读会话名，剔除 shell 提示与尾部仓库名。"""
    s = _TERM_TITLE_SPINNER_RE.sub("", (raw or "").strip()).strip()
    if not s:
        return ""
    if _SHELL_PROMPT_TITLE_RE.match(s) or s.lower() in _GENERIC_TERM_TITLES:
        return ""
    # Codex TUI 标题格式为 "<thread_name> | <cwd_basename>"
    if " | " in s:
        left = s.split(" | ", 1)[0].strip()
        if left:
            s = left
    if s.lower() in _GENERIC_TERM_TITLES or s.isdigit():
        return ""
    return s


def normalize_snapshot(machine: MachineConfig, raw: dict[str, Any]) -> dict[str, Any]:
    """将 Herdr session.snapshot 整理为前端与工具共用的稳定结构。"""
    workspaces = list(raw.get("workspaces") or [])
    tabs = list(raw.get("tabs") or [])
    panes = list(raw.get("panes") or [])
    worktrees = list(raw.get("worktrees") or [])
    agents = list(raw.get("agents") or [])
    by_pane = {str(a["pane_id"]): a for a in agents if isinstance(a, dict) and a.get("pane_id")}

    tabs_by_ws: dict[str, list[dict[str, Any]]] = {}
    for tab in tabs:
        ws_id = str(tab.get("workspace_id") or "")
        tabs_by_ws.setdefault(ws_id, []).append(tab)

    panes_by_tab: dict[str, list[dict[str, Any]]] = {}
    for pane in panes:
        tab_id = str(pane.get("tab_id") or "")
        panes_by_tab.setdefault(tab_id, []).append(pane)

    projects: list[dict[str, Any]] = []
    for ws in workspaces:
        ws_id = str(ws.get("workspace_id") or "")
        ws_tabs = tabs_by_ws.get(ws_id, [])
        sessions: list[dict[str, Any]] = []
        ws_cwd = str(ws.get("cwd") or "")
        for tab in ws_tabs:
            tab_id = str(tab.get("tab_id") or "")
            for pane in panes_by_tab.get(tab_id, []):
                pane_id = str(pane.get("pane_id") or "")
                record = by_pane.get(pane_id, {})
                seq = record.get("state_change_seq")
                agent = str(pane.get("agent") or record.get("agent") or pane.get("display_agent") or "")
                agent_name = str(record.get("name") or "")
                agent_session = pane.get("agent_session")
                pane_cwd = str(pane.get("foreground_cwd") or pane.get("cwd") or ws_cwd or "")
                if not ws_cwd and pane_cwd:
                    ws_cwd = pane_cwd
                term_title_raw = str(
                    pane.get("terminal_title_stripped")
                    or pane.get("terminal_title")
                    or record.get("terminal_title_stripped") or record.get("terminal_title")
                    or ""
                )
                base_title = str(tab.get("label") or tab.get("title") or pane.get("label") or pane.get("title") or agent_name or pane_id)
                clean_tt = clean_terminal_title(term_title_raw)
                title = clean_tt if (clean_tt and (base_title.isdigit() or base_title == pane_id)) else base_title
                sessions.append({
                    "id": f"{machine.id}/{pane_id}",
                    "machine_id": machine.id,
                    "workspace_id": ws_id,
                    "tab_id": tab_id,
                    "pane_id": pane_id,
                    "title": title,
                    "terminal_title": term_title_raw,
                    "agent": agent,
                    "agent_name": agent_name,
                    "agent_status": str(record.get("agent_status") or pane.get("agent_status") or "unknown"),
                    "state_change_seq": seq if isinstance(seq, int) and not isinstance(seq, bool) else None,
                    "terminal_id": str(record.get("terminal_id") or pane.get("terminal_id") or ""),
                    "launch_pending": bool(record.get("launch_pending")),
                    "agent_session": agent_session,
                    "cwd": pane_cwd,
                    "exited": bool(pane.get("exited") or record.get("exited") or record.get("agent_status") == "exited" or pane.get("agent_status") == "exited"),
                    "focused": bool(pane.get("focused")),
                    "revision": int(pane.get("revision") or 0),
                })
        ws_wt = ws.get("worktree") if isinstance(ws.get("worktree"), dict) else None
        ws_wts = [ws_wt] if ws_wt else [wt for wt in worktrees if str(wt.get("workspace_id") or "") == ws_id]
        if ws_wt and ws_wt.get("path"):
            ws_cwd = str(ws_wt["path"])
        ws_label = str(ws.get("label") or (Path(ws_cwd).name if ws_cwd else "") or ws_id)
        ws_branch = str(
            (ws_wt.get("branch") if ws_wt else "")
            or ws.get("branch")
            or (ws_wts[0].get("branch") if ws_wts and isinstance(ws_wts[0], dict) else "")
            or ""
        )
        projects.append({
            "id": f"{machine.id}/{ws_id}",
            "machine_id": machine.id,
            "workspace_id": ws_id,
            "label": ws_label,
            "name": ws_label,
            "cwd": ws_cwd,
            "branch": ws_branch,
            "active": bool(ws.get("focused")),
            "worktrees": ws_wts,
            "sessions": sessions,
        })

    return {
        "id": machine.id,
        "label": machine.label,
        "transport": machine.transport,
        "ssh_target": machine.ssh_target,
        "session": machine.session,
        "online": True,
        "error": None,
        "projects": projects,
    }

"""各 Harness 启动参数、本地 Transcript 定位与增量 GUI IR 解析（codex / agy / claude）。"""
from __future__ import annotations

import hashlib
import html
import json
import os
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, TypeGuard
from urllib.parse import unquote, urlparse

from .protocol import clean_terminal_title

_SESSION_ID_RE = re.compile(r"^[0-9a-fA-F-]{6,80}$")
_CODEX_ROLLOUT_ID_RE = re.compile(r"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})(?=\.jsonl$)")
_CODEX_INTERNAL_TAG_RE = re.compile(r"\s*<oai-mem-citation\b[^>]*>[\s\S]*?</oai-mem-citation>\s*", re.IGNORECASE)
_CODEX_INDEX_CACHE: tuple[tuple[str, int, int], dict[str, str], dict[str, str]] | None = None
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_USER_REQ_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.DOTALL)
_USER_REQ_OPEN_RE = re.compile(r"<USER_REQUEST>\s*(.*)", re.DOTALL)
_AGY_META_STRIP_RE = re.compile(
    r"\s*<(?:ADDITIONAL_METADATA|USER_SETTINGS_CHANGE)>.*?(?:</(?:ADDITIONAL_METADATA|USER_SETTINGS_CHANGE)>|$)",
    re.DOTALL,
)
_AGY_MODEL_CHANGE_RE = re.compile(r"Model Selection`\s+from\s+.*?\s+to\s+([^\n.(]+(?:\([^)]+\))?)", re.I)
_AGY_TS_HEADER_RE = re.compile(r"^(?:Created At:[^\n]*\n)?(?:Completed At:[^\n]*\n)?")
_CODEX_SYS_PREFIXES = (
    "# AGENTS.md instructions",
    "<environment_context>",
    "<permissions instructions>",
    "<INSTRUCTIONS>",
    "<collaboration_mode>",
    "<turn_aborted>",
    "<user_instructions>",
    "The following is the Codex agent history",
    ">>> RETAINED USER INSTRUCTIONS START",
)
_SCRIPT_HEADER_RE = re.compile(
    r"^Script (completed|failed|running(?: with cell ID [^\n]+)?)\n(?:Wall time [^\n]*\n)?(?:Output:\n?)?",
    re.M,
)
_PATCH_FILE_RE = re.compile(r"^\*\*\* (?:Add|Update|Delete) File:\s*(.+?)\s*$", re.M)
_PATCH_MOVE_RE = re.compile(r"^\*\*\* Move to:\s*(.+?)\s*$", re.M)
_ATTACH_IMG_RE = re.compile(r"^\s*附件图片路径:\s*(.+?)\s*$", re.MULTILINE)

_AGY_TOOL_ALIASES: dict[str, str] = {
    "run_command": "Bash",
    "command_status": "Bash",
    "send_command_input": "Bash",
    "view_file": "Read",
    "read_file": "Read",
    "view_file_outline": "Read",
    "view_code_item": "Read",
    "write_to_file": "Write",
    "write_file": "Write",
    "replace_file_content": "Edit",
    "edit_file": "Edit",
    "multi_replace_file_content": "MultiEdit",
    "search_web": "WebSearch",
    "read_url_content": "WebFetch",
    "grep_search": "Grep",
    "find_by_name": "Glob",
    "list_dir": "Glob",
    "ask_question": "ask_user_question",
}

_AGY_RESULT_RECORD_TYPES = frozenset({
    "GENERIC",
    "RUN_COMMAND",
    "VIEW_FILE",
    "LIST_DIRECTORY",
    "GREP_SEARCH",
    "CODE_ACTION",
    "FIND_BY_NAME",
    "SEARCH_WEB",
})

HARNESS_CATALOG: tuple[dict[str, Any], ...] = (
    {
        "id": "codex",
        "label": "Codex",
        "short": "OpenAI CLI",
        "supports_worktree": True,
        "efforts": ["low", "medium", "high", "xhigh", "max", "ultra"],
        "models": [],
        "default_permission": "on_request",
        "permission_modes": [
            {
                "id": "on_request",
                "label": "按需审批",
                "desc": "模型按需请求人工确认（-a on-request）",
                "flag": "-a on-request",
                "tone": "default",
            },
            {
                "id": "plan",
                "label": "只读规划",
                "desc": "只读沙箱，禁止写入与改写文件（-s read-only）",
                "flag": "-s read-only",
                "tone": "plan",
            },
            {
                "id": "auto_review",
                "label": "自动审查",
                "desc": "工作区可写 + 自动审批审查（--approve-for-me）",
                "flag": "--approve-for-me",
                "tone": "default",
            },
            {
                "id": "never",
                "label": "工作区全自动",
                "desc": "不弹窗确认，显式锁定工作区可写沙箱（-s workspace-write -a never）",
                "flag": "-s workspace-write -a never",
                "tone": "warn",
            },
            {
                "id": "bypass",
                "label": "跳过审批与沙箱",
                "desc": "绕过审批与沙箱隔离，命令直接执行（高风险）",
                "flag": "--dangerously-bypass-approvals-and-sandbox",
                "tone": "danger",
            },
        ],
    },
    {
        "id": "agy",
        "label": "Antigravity",
        "short": "Google agy CLI",
        "supports_worktree": True,
        "efforts": ["low", "medium", "high", "xhigh", "max"],
        "models": [],
        "default_permission": "default",
        "permission_modes": [
            {
                "id": "default",
                "label": "默认审批",
                "desc": "Antigravity 默认模式，按配置审批编辑与命令",
                "flag": "default",
                "tone": "default",
            },
            {
                "id": "accept_edits",
                "label": "自动接受编辑",
                "desc": "自动放行文件编辑，Shell 命令仍需确认（--mode accept-edits）",
                "flag": "--mode accept-edits",
                "tone": "default",
            },
            {
                "id": "plan",
                "label": "计划模式",
                "desc": "只读调研与规划方案，不修改代码（--mode plan）",
                "flag": "--mode plan",
                "tone": "plan",
            },
            {
                "id": "auto",
                "label": "自动模式",
                "desc": "启用 Antigravity Auto 模式（--mode auto）",
                "flag": "--mode auto",
                "tone": "warn",
            },
            {
                "id": "bypass",
                "label": "跳过全部确认",
                "desc": "无条件放行所有工具审批（--dangerously-skip-permissions）",
                "flag": "--dangerously-skip-permissions",
                "tone": "danger",
            },
        ],
    },
    {
        "id": "claude",
        "label": "Claude Code",
        "short": "Anthropic CLI",
        "supports_worktree": True,
        "efforts": ["low", "medium", "high", "max"],
        "models": [],
        "default_permission": "default",
        "permission_modes": [
            {
                "id": "default",
                "label": "默认审批",
                "desc": "修改文件与执行命令前确认（--permission-mode default）",
                "flag": "--permission-mode default",
                "tone": "default",
            },
            {
                "id": "accept_edits",
                "label": "自动接受编辑",
                "desc": "自动放行文件编辑，命令仍需确认（--permission-mode acceptEdits）",
                "flag": "--permission-mode acceptEdits",
                "tone": "default",
            },
            {
                "id": "plan",
                "label": "计划模式",
                "desc": "只读分析与规划（--permission-mode plan）",
                "flag": "--permission-mode plan",
                "tone": "plan",
            },
            {
                "id": "dont_ask",
                "label": "静默拒绝审批",
                "desc": "自动拒绝原本需要审批的工具调用（--permission-mode dontAsk）",
                "flag": "--permission-mode dontAsk",
                "tone": "warn",
            },
            {
                "id": "auto",
                "label": "自动模式",
                "desc": "由 Claude 分类器放行安全工具调用（--permission-mode auto）",
                "flag": "--permission-mode auto",
                "tone": "warn",
            },
            {
                "id": "bypass",
                "label": "跳过全部确认",
                "desc": "绕过全部权限检查，直接执行工具与命令（高风险）",
                "flag": "--dangerously-skip-permissions",
                "tone": "danger",
            },
        ],
    },
    {
        "id": "opencode",
        "label": "OpenCode",
        "short": "Multi-provider CLI",
        "supports_worktree": True,
        "efforts": [],
        "models": [],
        "default_permission": "default",
        "permission_modes": [
            {
                "id": "default",
                "label": "默认策略",
                "desc": "遵循 OpenCode 自身权限配置",
                "flag": "default",
                "tone": "default",
            },
        ],
    },
)

_HARNESS_BY_ID: dict[str, dict[str, Any]] = {str(item["id"]): item for item in HARNESS_CATALOG}

_PERMISSION_ALIASES: dict[str, dict[str, str]] = {
    "codex": {
        "ask": "on_request",
        "default": "on_request",
        "on-request": "on_request",
        "on_request": "on_request",
        "accept_edits": "auto_review",
        "accept-edits": "auto_review",
        "auto_review": "auto_review",
        "approve-for-me": "auto_review",
        "plan": "plan",
        "read-only": "plan",
        "read_only": "plan",
        "auto": "never",
        "never": "never",
        "bypass": "bypass",
        "yolo": "bypass",
        "dangerously-bypass-approvals-and-sandbox": "bypass",
    },
    "agy": {
        "ask": "default",
        "default": "default",
        "request-review": "default",
        "accept_edits": "accept_edits",
        "accept-edits": "accept_edits",
        "acceptedits": "accept_edits",
        "plan": "plan",
        "auto": "auto",
        "bypass": "bypass",
        "bypasspermissions": "bypass",
        "bypass_permissions": "bypass",
        "always-proceed": "bypass",
        "dangerously-skip-permissions": "bypass",
    },
    "claude": {
        "ask": "default",
        "default": "default",
        "accept_edits": "accept_edits",
        "accept-edits": "accept_edits",
        "acceptedits": "accept_edits",
        "plan": "plan",
        "auto": "auto",
        "dontask": "dont_ask",
        "dont_ask": "dont_ask",
        "dont-ask": "dont_ask",
        "bypass": "bypass",
        "bypasspermissions": "bypass",
        "bypass_permissions": "bypass",
        "dangerously-skip-permissions": "bypass",
    },
    "opencode": {
        "ask": "default",
        "default": "default",
    },
}


def default_permission_mode(kind: str) -> str:
    h = _HARNESS_BY_ID.get(kind.strip().lower())
    return str(h.get("default_permission") or "default") if h else "default"


def valid_permission_modes(kind: str) -> tuple[str, ...]:
    h = _HARNESS_BY_ID.get(kind.strip().lower())
    if not h:
        return ("default",)
    return tuple(str(m["id"]) for m in h.get("permission_modes", []) if isinstance(m, dict) and m.get("id"))


def normalize_permission_mode(kind: str, permission: str, *, strict: bool = False) -> str:
    """将权限模式按具体运行器归一为规范 ID；strict=True 时拒绝不支持的值。"""
    k = kind.strip().lower()
    raw = (permission or "").strip().lower()
    if not raw:
        return default_permission_mode(k)
    valid = valid_permission_modes(k)
    aliases = _PERMISSION_ALIASES.get(k, {})
    mapped = aliases.get(raw, raw)
    if mapped in valid:
        return mapped
    if strict:
        raise ValueError(f"运行器 {k or '未知'} 不支持权限模式 {permission!r}（支持：{', '.join(valid)}）")
    return default_permission_mode(k)


def clip_text(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + "\n…"


def clean_input_obj(obj: Any, depth: int = 0) -> Any:
    if isinstance(obj, str):
        return clip_text(obj, 4000)
    if isinstance(obj, list):
        return "…" if depth > 3 else [clean_input_obj(x, depth + 1) for x in obj[:40]]
    if isinstance(obj, dict):
        return "…" if depth > 3 else {str(k): clean_input_obj(v, depth + 1) for k, v in obj.items()}
    return obj


def _extract_patch_files(patch: str) -> list[str]:
    files = [m.group(1).strip() for m in _PATCH_FILE_RE.finditer(patch)]
    if not files:
        files = [m.group(1).strip() for m in _PATCH_MOVE_RE.finditer(patch)]
    return files


def _patch_to_unified_diff(patch: str) -> str:
    """将 Codex `*** Begin Patch` 格式转为标准 unified diff，供 Akashic 原生 Diff 视图着色。"""
    lines = patch.splitlines()
    out: list[str] = []
    cur_file = ""
    for line in lines:
        if line.startswith("*** Begin Patch") or line.startswith("*** End Patch"):
            continue
        if line.startswith("*** Add File: "):
            cur_file = line[len("*** Add File: ") :].strip()
            out.append("--- /dev/null")
            out.append(f"+++ b/{cur_file}")
            out.append("@@ -0,0 +1 @@")
            continue
        if line.startswith("*** Update File: "):
            cur_file = line[len("*** Update File: ") :].strip()
            out.append(f"--- a/{cur_file}")
            out.append(f"+++ b/{cur_file}")
            continue
        if line.startswith("*** Delete File: "):
            cur_file = line[len("*** Delete File: ") :].strip()
            out.append(f"--- a/{cur_file}")
            out.append("+++ /dev/null")
            continue
        if line.startswith("*** Move to: "):
            cur_file = line[len("*** Move to: ") :].strip()
            out.append(f"+++ b/{cur_file}")
            continue
        if line.startswith("@@"):
            out.append(line if "@@" in line[2:] else f"@@ -1 +1 @@ {line[2:].strip()}".rstrip())
            continue
        if line.startswith(("+", "-", " ")):
            out.append(line)
        elif cur_file and line:
            out.append(" " + line)
    return "\n".join(out) if out else patch


def summarize_tool(name: str, args: dict[str, Any]) -> str | None:
    def pick(*keys: str) -> str:
        for k in keys:
            v = args.get(k)
            if isinstance(v, str) and v.strip():
                return v.strip()
        return ""

    low = name.lower()
    if low == "apply_patch":
        path = pick("path", "file_path")
        if path:
            return clip_text(path, 140)
        patch = pick("patch", "input")
        files = _extract_patch_files(patch)
        if files:
            return clip_text(files[0] if len(files) == 1 else f"{files[0]} 等 {len(files)} 个文件", 140)
        return None
    if low in {"bash", "shell", "exec_command", "run_command", "container.exec"}:
        summary = pick("description", "toolSummary", "toolAction", "CommandLine", "command", "cmd")
    elif low in {"read", "read_file", "view_file", "edit", "edit_file", "multiedit", "write", "write_file", "write_to_file"}:
        summary = pick("toolAction", "toolSummary", "AbsolutePath", "TargetFile", "Path", "file_path", "path", "target")
    elif low in {"grep", "glob", "search", "websearch", "webfetch", "search_web"}:
        summary = pick("toolAction", "toolSummary", "Query", "query", "Pattern", "pattern", "Url", "url", "SearchPath", "SearchDirectory")
    else:
        summary = pick(
            "toolAction", "toolSummary", "description", "title",
            "CommandLine", "command", "cmd", "AbsolutePath", "TargetFile", "Path", "path", "query", "Query", "url", "Url",
        )
    if not summary:
        return None
    compact = " ".join(summary.split())
    return clip_text(compact, 140)


def build_launch_args(
    kind: str,
    model: str = "",
    effort: str = "",
    permission: str = "",
    *,
    speed: str = "",
    mcp_script_path: str = "",
) -> list[str]:
    """按 Harness 原生 CLI 语义构造透传在 `herdr agent start ... --` 之后的参数。"""
    args: list[str] = []
    k = kind.strip().lower()
    m = model.strip()
    eff = effort.strip().lower()
    perm = normalize_permission_mode(k, permission, strict=False)

    if k == "codex":
        if m:
            args.extend(["-m", m])
        if eff in {"none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra", "persistent"}:
            args.extend(["-c", f'model_reasoning_effort="{eff}"'])
        if speed in ("default", "fast", "ultrafast"):
            args.extend(["-c", f'service_tier="{speed}"'])
        if mcp_script_path.strip():
            # Codex 默认会过滤 stdio 子进程环境，桥接端需要真实窗格才能把 Design 发回原会话。
            args.extend([
                "-c", 'mcp_servers.akashic.command="python3"',
                "-c", f"mcp_servers.akashic.args=[{json.dumps(mcp_script_path.strip())}]",
                "-c", 'mcp_servers.akashic.env_vars=["HERDR_PANE_ID","HC_TERMINAL_ID","AKASHIC_HERDR_PANE_ID"]',
            ])
        if perm == "bypass":
            args.append("--dangerously-bypass-approvals-and-sandbox")
        elif perm == "never":
            args.extend(["-s", "workspace-write", "-a", "never"])
        elif perm == "auto_review":
            args.append("--approve-for-me")
        elif perm == "plan":
            args.extend(["-s", "read-only", "-a", "on-request"])
        else:
            args.extend(["-a", "on-request"])
    elif k == "agy":
        if m:
            args.extend(["--model", m])
        if eff in {"low", "medium", "high", "xhigh", "max"}:
            args.extend(["--effort", eff])
        if perm == "bypass":
            args.append("--dangerously-skip-permissions")
        elif perm == "accept_edits":
            args.extend(["--mode", "accept-edits"])
        elif perm == "plan":
            args.extend(["--mode", "plan"])
        elif perm == "auto":
            args.extend(["--mode", "auto"])
    elif k == "claude":
        if m:
            args.extend(["--model", m])
        if eff in {"low", "medium", "high", "max"}:
            args.extend(["--effort", eff])
        if perm == "bypass":
            args.append("--dangerously-skip-permissions")
        elif perm == "accept_edits":
            args.extend(["--permission-mode", "acceptEdits"])
        elif perm == "plan":
            args.extend(["--permission-mode", "plan"])
        elif perm == "dont_ask":
            args.extend(["--permission-mode", "dontAsk"])
        elif perm == "auto":
            args.extend(["--permission-mode", "auto"])
        elif perm == "default":
            args.extend(["--permission-mode", "default"])
    elif m:
        args.extend(["--model", m])
    return args


def _agy_app_roots() -> list[Path]:
    roots: list[Path] = []
    for env_key in ("ANTIGRAVITY_APP_DATA_DIR", "JETSKI_APP_DATA_DIR"):
        val = os.environ.get(env_key, "").strip()
        if val:
            p = Path(val).expanduser()
            if p.is_dir() and p not in roots:
                roots.append(p)
    gem_dir = Path(os.environ.get("ANTIGRAVITY_GEMINI_DIR") or (Path.home() / ".gemini"))
    for name in ("antigravity-cli", "antigravity"):
        p = gem_dir / name
        if p.is_dir() and p not in roots:
            roots.append(p)
    if gem_dir.is_dir():
        try:
            for child in gem_dir.iterdir():
                if child.is_dir() and child not in roots and ((child / "brain").is_dir() or (child / "presence").is_dir()):
                    roots.append(child)
        except OSError:
            pass
    return roots


_AGY_ISO_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2}:\d{2})(?:\.(\d+))?(.*)$")


def _pane_id_matches_env(want_pane: str, env_raw: bytes, herdr_session: str = "") -> bool:
    """精确匹配 HERDR_PANE_ID 或 HC_TERMINAL_ID（兼容 Herdr.app 的 hc:<id> 命名，对齐 Alma pJr）。"""
    entries = env_raw.split(b"\x00")
    if herdr_session and not want_pane.startswith("hc:"):
        session = next((v[14:] for v in entries if v.startswith(b"HERDR_SESSION=")), b"default")
        if session != herdr_session.encode():
            return False
    for item in entries:
        if item.startswith(b"HERDR_PANE_ID="):
            if item[14:].decode("utf-8", errors="ignore").strip() == want_pane:
                return True
        elif item.startswith(b"HC_TERMINAL_ID="):
            raw = item[15:].decode("utf-8", errors="ignore").strip()
            if raw and (raw == want_pane or (raw if raw.startswith("hc:") else f"hc:{raw}") == want_pane):
                return True
    return False


def _scan_proc_for_pane(agent: str, pane_id: str, herdr_session: str = "") -> tuple[str | None, bool]:
    """扫描 /proc 精确匹配属于该 pane 的活进程及其打开的会话文件（对齐 Alma fJt，不做 cwd 串台回退）。

    返回 `(matched_value, pane_seen)`：
    - `pane_seen=True` 表示已确认该 pane 的 agent 进程存在；若尚未打开 lock/rollout，调用方必须等待而不得落入 cwd 启发式回退。
    - 同一进程持有多个 presence/*.lock 或 rollout-*.jsonl 时取 mtime 最新的一个。
    """
    proc_root = Path("/proc")
    want_pane = pane_id.strip()
    if not want_pane or not proc_root.is_dir():
        return None, False
    pane_seen = False
    best_val: str | None = None
    best_mtime = -1.0
    try:
        entries = [d for d in proc_root.iterdir() if d.name.isdigit()]
    except OSError:
        return None, False
    for pdir in entries:
        try:
            cmdline = (pdir / "cmdline").read_bytes().decode("utf-8", errors="ignore").lower()
        except OSError:
            continue
        if agent == "codex" and "codex" not in cmdline:
            continue
        if agent == "agy" and "agy" not in cmdline and "antigravity" not in cmdline:
            continue
        try:
            env_raw = (pdir / "environ").read_bytes()
        except OSError:
            continue
        if not _pane_id_matches_env(want_pane, env_raw, herdr_session):
            continue
        pane_seen = True
        fd_dir = pdir / "fd"
        try:
            for fd in fd_dir.iterdir():
                try:
                    target = os.readlink(fd)
                except OSError:
                    continue
                if agent == "codex" and "/sessions/" in target and target.endswith(".jsonl") and "rollout-" in target:
                    tp = Path(target)
                    if tp.is_file():
                        try:
                            mt = tp.stat().st_mtime
                        except OSError:
                            mt = 0.0
                        if best_val is None or mt > best_mtime:
                            best_val, best_mtime = target, mt
                elif agent == "agy" and "/presence/" in target and target.endswith(".lock"):
                    cid = Path(target).stem.lower()
                    if _SESSION_ID_RE.match(cid):
                        try:
                            mt = Path(target).stat().st_mtime
                        except OSError:
                            mt = 0.0
                        if best_val is None or mt > best_mtime:
                            best_val, best_mtime = cid, mt
        except OSError:
            continue
    return best_val, pane_seen


def _parse_agy_iso_ms(raw: Any) -> float:
    if not isinstance(raw, str):
        return 0.0
    m = _AGY_ISO_RE.match(raw.strip())
    if not m:
        return 0.0
    date_part, time_part, frac_part, tz_part = m.groups()
    frac = f".{frac_part[:6].ljust(6, '0')}" if frac_part else ""
    tz = (tz_part or "Z").strip()
    if tz == "Z":
        tz = "+00:00"
    try:
        dt = datetime.fromisoformat(f"{date_part}T{time_part}{frac}{tz}")
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp() * 1000.0
    except ValueError:
        return 0.0


def _uri_to_resolved_path(uri: str) -> str:
    if not isinstance(uri, str) or not uri.startswith("file:"):
        return ""
    try:
        parsed = urlparse(uri)
        raw_path = unquote(parsed.path or "")
        if not raw_path:
            return ""
        return str(Path(raw_path).expanduser().resolve())
    except OSError:
        return ""


def _locate_agy_by_summaries_db(
    cwd: str,
    *,
    since_ms: float = 0.0,
    excluded_ids: set[str] | frozenset[str] | None = None,
) -> str | None:
    """对齐 Alma Qia/Jia：仅从 conversation_summaries.db 匹配 `since_ms - 5s` 之后更新且未被其他 pane 占用的会话。"""
    if not cwd or since_ms <= 0.0:
        return None
    try:
        resolved_cwd = str(Path(cwd).expanduser().resolve())
    except OSError:
        return None
    excl = {x.lower() for x in (excluded_ids or ()) if x}
    cutoff_ms = since_ms - 5000.0
    best_id: str | None = None
    best_at = -1.0
    for root in _agy_app_roots():
        db_path = root / "conversation_summaries.db"
        if not db_path.is_file():
            continue
        con: sqlite3.Connection | None = None
        try:
            con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=1.0)
            rows = con.execute(
                "SELECT conversation_id, workspace_uris, last_modified_time "
                "FROM conversation_summaries WHERE step_count > 0"
            ).fetchall()
        except (sqlite3.Error, OSError):
            continue
        finally:
            if con is not None:
                con.close()
        for cid, uris_raw, modified_raw in rows:
            if not isinstance(cid, str) or not _SESSION_ID_RE.match(cid):
                continue
            cid_low = cid.lower()
            if cid_low in excl:
                continue
            at_ms = _parse_agy_iso_ms(modified_raw)
            if at_ms < cutoff_ms:
                continue
            try:
                uris = json.loads(uris_raw) if isinstance(uris_raw, str) else []
            except ValueError:
                continue
            if not isinstance(uris, list):
                continue
            if any(_uri_to_resolved_path(u) == resolved_cwd for u in uris if isinstance(u, str)):
                if at_ms > best_at:
                    best_id, best_at = cid_low, at_ms
    return best_id


def _locate_codex_by_cwd(
    cwd: str,
    *,
    since_ms: float = 0.0,
    excluded_ids: set[str] | frozenset[str] | None = None,
) -> Path | None:
    if not cwd:
        return None
    resolved_cwd = str(Path(cwd).expanduser().resolve())
    codex_home = Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex"))
    excl = {x.lower() for x in (excluded_ids or ()) if x}
    cutoff_s = (since_ms - 5000.0) / 1000.0 if since_ms > 0.0 else 0.0
    # 1. Try state_*.sqlite threads table first (fast O(1) index).
    for db_path in sorted(codex_home.glob("state_*.sqlite"), key=lambda p: p.stat().st_mtime, reverse=True):
        try:
            con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=1.0)
            try:
                rows = con.execute(
                    "SELECT id, updated_at FROM threads WHERE cwd = ? ORDER BY updated_at DESC LIMIT 8",
                    (resolved_cwd,),
                ).fetchall()
            finally:
                con.close()
            for tid, updated_at in rows:
                if not isinstance(tid, str) or not _SESSION_ID_RE.match(tid):
                    continue
                if tid.lower() in excl:
                    continue
                if cutoff_s > 0.0 and isinstance(updated_at, (int, float)):
                    ts_s = float(updated_at) / 1000.0 if float(updated_at) > 1e12 else float(updated_at)
                    if ts_s < cutoff_s:
                        continue
                hit = locate_local_transcript("codex", "id", tid, cwd)
                if hit:
                    if cutoff_s > 0.0:
                        try:
                            if hit.stat().st_mtime < cutoff_s:
                                continue
                        except OSError:
                            continue
                    return hit
        except (sqlite3.Error, OSError):
            continue
    # 2. Fallback: inspect newest 40 rollout files' first line session_meta.cwd.
    sess_root = codex_home / "sessions"
    if not sess_root.is_dir():
        return None
    cands: list[tuple[float, Path]] = []
    for p in sess_root.rglob("rollout-*.jsonl"):
        try:
            mtime = p.stat().st_mtime
        except OSError:
            continue
        if cutoff_s > 0.0 and mtime < cutoff_s:
            continue
        cands.append((mtime, p))
    cands.sort(key=lambda pair: pair[0], reverse=True)
    for _, p in cands[:40]:
        m_id = _CODEX_ROLLOUT_ID_RE.search(p.name)
        if m_id and m_id.group(1).lower() in excl:
            continue
        try:
            with p.open("rb") as fh:
                first = fh.readline(32768)
            obj = json.loads(first.decode("utf-8", errors="replace"))
            meta_cwd = (obj.get("payload") or {}).get("cwd") if isinstance(obj, dict) else None
            if isinstance(meta_cwd, str) and str(Path(meta_cwd).expanduser().resolve()) == resolved_cwd:
                return p
        except (OSError, ValueError):
            continue
    return None


def _codex_session_index() -> tuple[dict[str, str], dict[str, str]]:
    """读取并缓存 ~/.codex/session_index.jsonl，提供 thread_name <-> session_id 双向映射。"""
    global _CODEX_INDEX_CACHE
    idx_path = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "session_index.jsonl"
    try:
        st = idx_path.stat()
    except OSError:
        return {}, {}
    sig = (str(idx_path), st.st_mtime_ns, st.st_size)
    if _CODEX_INDEX_CACHE is not None and _CODEX_INDEX_CACHE[0] == sig:
        return _CODEX_INDEX_CACHE[1], _CODEX_INDEX_CACHE[2]
    id_by_name: dict[str, str] = {}
    name_by_id: dict[str, str] = {}
    try:
        for raw_line in idx_path.read_text(encoding="utf-8", errors="replace").splitlines():
            if not raw_line.startswith("{"):
                continue
            try:
                rec = json.loads(raw_line)
            except json.JSONDecodeError:
                continue
            sid = str(rec.get("id") or "").strip()
            tname = str(rec.get("thread_name") or "").strip()
            if sid and tname:
                name_by_id[sid] = tname
                id_by_name[tname.lower()] = sid
    except OSError:
        return {}, {}
    _CODEX_INDEX_CACHE = (sig, id_by_name, name_by_id)
    return id_by_name, name_by_id


def _clean_codex_assistant_text(text: str) -> str:
    """剔除 Codex 内部记忆引用标签（<oai-mem-citation>）等不应直接裸露给用户的内部块。"""
    if not text:
        return ""
    if "<oai-mem-citation" in text or "<OAI-MEM-CITATION" in text:
        text = _CODEX_INTERNAL_TAG_RE.sub("\n\n", text)
    return text.strip()


def _humanize_mcp_tool_name(name: str) -> str:
    """将 mcp__codex_apps__github_get_pr_info 等原始 MCP 工具名压缩为更克制的可读名称。"""
    if not name.startswith("mcp__"):
        return name
    parts = [p for p in name.split("__") if p]
    if len(parts) >= 3:
        tool_part = parts[-1]
        server_part = parts[1]
        if server_part in {"codex_apps", "default"}:
            return tool_part.replace("_", " ")
        return f"{server_part}: {tool_part}"
    return parts[-1] if parts else name


def locate_local_transcript(
    agent: str,
    kind: str,
    value: str,
    cwd: str = "",
    pane_id: str = "",
    terminal_title: str = "",
    *,
    herdr_session: str = "",
    since_ms: float = 0.0,
    excluded_ids: set[str] | frozenset[str] | None = None,
    has_cwd_rival: bool = False,
) -> Path | None:
    """将 pane.agent_session 映射到本机落盘 Transcript 文件，缺失时依次检查进程、终端标题和时间窗。"""
    if kind == "path" and value:
        p = Path(value).expanduser()
        return p if p.is_file() else None
    home = Path.home()
    a = agent.lower()
    if a == "agy":
        conv_id = value.strip().lower() if value and _SESSION_ID_RE.match(value) else ""
        if not conv_id:
            proc_hit, pane_seen = _scan_proc_for_pane("agy", pane_id, herdr_session)
            if proc_hit and _SESSION_ID_RE.match(proc_hit):
                conv_id = proc_hit.lower()
            elif pane_seen:
                # 活进程已就位但尚未打开 presence/<uuid>.lock，等待其落盘而非回退到历史会话。
                return None
        if not conv_id and cwd and not has_cwd_rival:
            conv_id = _locate_agy_by_summaries_db(cwd, since_ms=since_ms, excluded_ids=excluded_ids) or ""
        if not conv_id:
            return None
        for root in _agy_app_roots():
            cand = root / "brain" / conv_id.lower() / ".system_generated" / "logs" / "transcript.jsonl"
            if cand.is_file():
                return cand
        return None
    if a == "codex":
        if not value or not _SESSION_ID_RE.match(value):
            # 不同终端可以有完全相同的首条提示。打开的 rollout 比标题更可靠。
            proc_hit, pane_seen = _scan_proc_for_pane("codex", pane_id, herdr_session)
            if proc_hit and Path(proc_hit).is_file():
                return Path(proc_hit)
            if pane_seen and has_cwd_rival:
                return None  # 新进程尚未写入，标题可能仍属于同目录的另一个会话。
            cleaned_tt = clean_terminal_title(terminal_title)
            if cleaned_tt:
                id_by_name, _ = _codex_session_index()
                matched_id = id_by_name.get(cleaned_tt.lower())
                if matched_id and matched_id not in (excluded_ids or ()):
                    hit = locate_local_transcript("codex", "id", matched_id, cwd)
                    if hit:
                        return hit
            if pane_seen:
                return None
            if has_cwd_rival:
                return None
            return _locate_codex_by_cwd(cwd, since_ms=since_ms, excluded_ids=excluded_ids)
        roots = [Path(os.environ.get("CODEX_HOME") or home / ".codex") / "sessions"]
        best: Path | None = None
        best_mtime = -1.0
        for root in roots:
            if not root.is_dir():
                continue
            for p in root.rglob("rollout-*.jsonl"):
                name = p.name
                if name.endswith(f"-{value}.jsonl") or f"-{value}_" in name or name.endswith(f"_{value}.jsonl"):
                    try:
                        mtime = p.stat().st_mtime
                    except OSError:
                        continue
                    if mtime > best_mtime:
                        best, best_mtime = p, mtime
        return best
    if not value or not _SESSION_ID_RE.match(value):
        return None
    if a == "claude":
        proj_root = Path(os.environ.get("CLAUDE_CONFIG_DIR") or home / ".claude") / "projects"
        if cwd:
            slug = re.sub(r"[^A-Za-z0-9]", "-", cwd)
            cand = proj_root / slug / f"{value}.jsonl"
            if cand.is_file():
                return cand
        if proj_root.is_dir():
            for d in proj_root.iterdir():
                cand = d / f"{value}.jsonl"
                if cand.is_file():
                    return cand
    return None


def _hash_id(prefix: str, raw: bytes) -> str:
    return f"{prefix}-{hashlib.sha1(raw).hexdigest()[:14]}"


def _merge_attached_images(text: str, existing: list[str]) -> list[str]:
    seen = list(existing)
    for m in _ATTACH_IMG_RE.finditer(text):
        p = m.group(1).strip()
        if p and p not in seen:
            seen.append(p)
    return seen


def _is_codex_guardian_json(text: str) -> bool:
    s = text.strip()
    if not (s.startswith("{") and s.endswith("}")):
        return False
    if '"risk_level"' not in s:
        return False
    return any(k in s for k in ('"outcome"', '"user_authorization"', '"rationale"'))


def _strip_shell_wrapper(cmd: Any) -> str:
    if isinstance(cmd, list):
        parts = [str(x) for x in cmd]
        if len(parts) == 3 and parts[1] in {"-c", "-lc"} and parts[0].endswith(("sh", "bash", "zsh")):
            return parts[2]
        return " ".join(parts)
    return str(cmd or "")


# ---- Codex V8 JS isolate (`name == "exec"`) cell parser (借鉴 Alma yKr + 扩展 apply_patch) ----

def _read_js_string(src: str, pos: int) -> tuple[str | None, int]:
    if pos >= len(src):
        return None, pos
    if src.startswith("String.raw`", pos):
        end = src.find("`", pos + 11)
        if end < 0:
            return None, pos
        return src[pos + 11 : end], end + 1
    quote = src[pos]
    if quote not in {'"', "'", "`"}:
        return None, pos
    i = pos + 1
    out: list[str] = []
    n = len(src)
    while i < n:
        ch = src[i]
        if ch == "\\" and i + 1 < n:
            nxt = src[i + 1]
            esc_map = {"n": "\n", "r": "\r", "t": "\t", "\\": "\\", '"': '"', "'": "'", "`": "`"}
            if nxt in esc_map:
                out.append(esc_map[nxt])
                i += 2
            elif nxt == "u" and i + 5 < n:
                hex_part = src[i + 2 : i + 6]
                try:
                    out.append(chr(int(hex_part, 16)))
                    i += 6
                except ValueError:
                    out.append(nxt)
                    i += 2
            else:
                out.append(nxt)
                i += 2
            continue
        if ch == quote:
            return "".join(out), i + 1
        out.append(ch)
        i += 1
    return None, pos


def _skip_ws(src: str, pos: int) -> int:
    n = len(src)
    while pos < n and src[pos] in " \t\r\n":
        pos += 1
    return pos


def _find_matching_delim(src: str, pos: int, open_ch: str, close_ch: str) -> int:
    depth = 0
    i = pos
    n = len(src)
    while i < n:
        ch = src[i]
        if ch in {'"', "'", "`"}:
            _, nxt = _read_js_string(src, i)
            i = nxt if nxt > i else i + 1
            continue
        if ch == open_ch:
            depth += 1
        elif ch == close_ch:
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return -1


def _extract_js_var_strings(src: str) -> dict[str, str]:
    env: dict[str, str] = {}
    for m in re.finditer(r"\b(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*", src):
        val, _ = _read_js_string(src, m.end())
        if val is not None:
            env[m.group(1)] = val
    return env


def _parse_js_object_shallow(obj_src: str, var_env: dict[str, str]) -> dict[str, Any]:
    res: dict[str, Any] = {}
    i = 1
    n = len(obj_src) - 1
    while i < n:
        i = _skip_ws(obj_src, i)
        if i >= n:
            break
        if obj_src[i] == ",":
            i += 1
            continue
        if obj_src[i] in {'"', "'"}:
            key, i = _read_js_string(obj_src, i)
            if key is None:
                break
        else:
            km = re.match(r"([A-Za-z_$][\w$]*)", obj_src[i:])
            if not km:
                i += 1
                continue
            key = km.group(1)
            i += len(key)
        i = _skip_ws(obj_src, i)
        if i >= n or obj_src[i] != ":":
            # Shorthand property like {cmd}
            if key in var_env:
                res[key] = var_env[key]
            continue
        i = _skip_ws(obj_src, i + 1)
        if i >= n:
            break
        if obj_src[i] in {'"', "'", "`"} or obj_src.startswith("String.raw`", i):
            val, nxt = _read_js_string(obj_src, i)
            if val is not None:
                res[key] = val
                i = nxt
                continue
        if obj_src[i] == "{":
            end = _find_matching_delim(obj_src, i, "{", "}")
            i = (end + 1) if end >= 0 else n
            continue
        if obj_src[i] == "[":
            end = _find_matching_delim(obj_src, i, "[", "]")
            i = (end + 1) if end >= 0 else n
            continue
        vm = re.match(r"([A-Za-z0-9_$.+-]+)", obj_src[i:])
        if vm:
            tok = vm.group(1)
            i += len(tok)
            if tok == "true":
                res[key] = True
            elif tok == "false":
                res[key] = False
            elif tok == "null":
                res[key] = None
            elif tok in var_env:
                res[key] = var_env[tok]
            else:
                try:
                    res[key] = int(tok) if tok.isdigit() else float(tok)
                except ValueError:
                    res[key] = tok
        else:
            i += 1
    return res


def _extract_codex_js_calls(code: str) -> tuple[list[tuple[str, dict[str, Any]]], bool]:
    """解析 Codex `exec` V8 isolate 脚本中的 `tools.<fn>(...)` 调用。返回 (calls, is_pure_poll)。"""
    var_env = _extract_js_var_strings(code)
    calls: list[tuple[str, dict[str, Any]]] = []
    all_polls = True
    found_any = False

    for m in re.finditer(r"\btools\.([A-Za-z_][\w]*)\s*\(", code):
        fn = m.group(1)
        open_idx = m.end() - 1
        close_idx = _find_matching_delim(code, open_idx, "(", ")")
        if close_idx < 0:
            continue
        arg_src = code[open_idx + 1 : close_idx].strip()
        found_any = True

        if fn == "write_stdin":
            parsed = _parse_js_object_shallow(arg_src, var_env) if arg_src.startswith("{") else {}
            if not str(parsed.get("chars") or ""):
                continue
            all_polls = False
            calls.append(("Bash", {"command": f"[stdin] {parsed.get('chars')}"}))
            continue

        all_polls = False
        if fn in {"exec_command", "shell", "shell_command"}:
            parsed = _parse_js_object_shallow(arg_src, var_env) if arg_src.startswith("{") else {}
            cmd = str(parsed.get("cmd") or parsed.get("command") or "")
            if not cmd and arg_src:
                sval, _ = _read_js_string(arg_src, 0)
                if sval is not None:
                    cmd = sval
            args: dict[str, Any] = {"command": cmd}
            if parsed.get("workdir"):
                args["workdir"] = str(parsed["workdir"])
            if parsed.get("sandbox_permissions") == "require_escalated":
                args["sandbox_permissions"] = "require_escalated"
            if parsed.get("justification"):
                args["justification"] = str(parsed["justification"])
            calls.append(("Bash", args))
        elif fn == "apply_patch":
            patch_str: str | None = None
            if arg_src.startswith("{"):
                parsed = _parse_js_object_shallow(arg_src, var_env)
                raw_p = parsed.get("patch") or parsed.get("input")
                if isinstance(raw_p, str):
                    patch_str = raw_p
            elif arg_src:
                sval, _ = _read_js_string(arg_src, 0)
                if sval is not None:
                    patch_str = sval
                elif arg_src in var_env:
                    patch_str = var_env[arg_src]
            patch_val = patch_str or arg_src
            files = _extract_patch_files(patch_val)
            args = {"patch": patch_val}
            if files:
                args["path"] = files[0]
            calls.append(("apply_patch", args))
        else:
            if arg_src.startswith("{"):
                parsed = _parse_js_object_shallow(arg_src, var_env)
                calls.append((fn, parsed))
            else:
                sval, _ = _read_js_string(arg_src, 0)
                calls.append((fn, {"input": sval if sval is not None else arg_src}))

    return calls, (found_any and all_polls)


def _parse_codex_cell_output(out: Any) -> tuple[list[dict[str, Any]], str, bool]:
    """解析 Codex 0.175.0 `custom_tool_call_output`（剥离 Script completed 头与 chunk_id JSON 块）。"""
    blocks: list[str] = []
    if isinstance(out, list):
        for part in out:
            if isinstance(part, dict) and part.get("type") in {"input_text", "output_text", "text"} and isinstance(part.get("text"), str):
                blocks.append(part["text"])
            elif isinstance(part, str):
                blocks.append(part)
    elif isinstance(out, str):
        blocks.append(out)
    elif out is not None:
        blocks.append(json.dumps(out, ensure_ascii=False))

    combined = "\n".join(b.rstrip("\n") for b in blocks)
    combined = _ANSI_RE.sub("", combined)
    is_script_failed = combined.lstrip().startswith("Script failed")

    parsed_entries: list[dict[str, Any]] = []
    plain_parts: list[str] = []
    for raw_block in blocks:
        clean = _ANSI_RE.sub("", raw_block).strip()
        clean = _SCRIPT_HEADER_RE.sub("", clean).strip()
        if not clean:
            continue
        # Handle JSON object output blocks like {"chunk_id":..., "exit_code":0, "output":"..."}
        if clean.startswith("{") and clean.endswith("}"):
            try:
                obj = json.loads(clean)
                if isinstance(obj, dict):
                    if obj == {}:
                        parsed_entries.append({"output": "", "exit_code": 0, "empty_ok": True})
                        continue
                    if "output" in obj or "exit_code" in obj or "chunk_id" in obj or "error" in obj:
                        parsed_entries.append(obj)
                        continue
            except json.JSONDecodeError:
                pass
        # Handle legacy [index, {output, exit_code}] lines
        if clean.startswith("["):
            try:
                arr = json.loads(clean)
                if isinstance(arr, list) and len(arr) == 2 and type(arr[0]) is int and isinstance(arr[1], dict):
                    parsed_entries.append(arr[1])
                    continue
                if isinstance(arr, list) and all(isinstance(x, dict) for x in arr):
                    for x in arr:
                        val = x.get("value") if isinstance(x.get("value"), dict) else x
                        parsed_entries.append(val)
                    continue
            except json.JSONDecodeError:
                pass
        plain_parts.append(clean)

    plain = "\n".join(p for p in plain_parts if p).strip()
    return parsed_entries, plain, is_script_failed


def _codex_settings(payload: dict[str, Any]) -> dict[str, str]:
    """兼容 turn_context、平铺事件和 0.180 的 thread_settings 快照。"""
    source: dict[str, Any] = payload["thread_settings"] if isinstance(payload.get("thread_settings"), dict) else payload
    values: dict[str, str] = {}
    for key in ("model", "effort", "cwd"):
        val = source.get(key) or (source.get("reasoning_effort") if key == "effort" else None)
        if isinstance(val, str) and val.strip():
            values[key] = val.strip()
    tier = source.get("service_tier")
    if isinstance(tier, str) and tier in ("priority", "fast", "default", "ultrafast"):
        values["speed"] = "fast" if tier == "priority" else tier
    return values


def _normalize_codex_call(payload: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    raw_name = str(payload.get("name") or "tool")
    raw_args = payload.get("arguments")
    if isinstance(raw_args, str):
        try:
            parsed = json.loads(raw_args)
            args = parsed if isinstance(parsed, dict) else {"input": raw_args}
        except json.JSONDecodeError:
            args = {"input": raw_args}
    elif isinstance(raw_args, dict):
        args = dict(raw_args)
    elif payload.get("input") is not None:
        args = {"input": payload.get("input")}
    elif isinstance(payload.get("action"), dict):
        args = dict(payload["action"])
    else:
        args = {}
    if raw_name == "apply_patch":
        patch = str(args.get("patch") or args.get("input") or "")
        files = _extract_patch_files(patch)
        return "apply_patch", {"patch": patch, **({"path": files[0]} if files else {})}
    if raw_name in {"shell", "container.exec", "exec_command"} or payload.get("type") == "local_shell_call":
        cmd = _strip_shell_wrapper(args.get("cmd") or args.get("command") or "")
        return "Bash", {"command": cmd, **({"workdir": args["workdir"]} if args.get("workdir") else {})}
    return _humanize_mcp_tool_name(raw_name), args


def _codex_command_completed(
    event: dict[str, Any], pending: dict[str, dict[str, Any]], fallback_id: str, ts: Any,
) -> dict[str, Any]:
    """命令可能在 JS 返回、甚至本轮中断后才结束，优先认进程，再认命令和工作目录。"""
    command = _strip_shell_wrapper(event.get("command") or "").strip()
    cwd = str(event.get("cwd") or "")
    if cwd.startswith("file://"):
        cwd = unquote(urlparse(cwd).path)
    process = str(event.get("process_id") or "")
    key = str(event.get("id") or fallback_id)
    row = pending.get("__execution__:" + key)

    # 1. 同文并行命令的进程号不同。多次等待同一个命令也只更新一张卡片。
    if row is None:
        fallback = None
        for candidate in pending.values():
            tool = candidate.get("tool")
            if not tool or tool["name"] != "Bash" or tool.get("execution_id"):
                continue
            if process and tool.get("process_id"):
                if process == tool["process_id"]:
                    row = candidate
                    break
                continue
            if tool["done"]:
                continue
            args = tool["input"]
            asked = str(args.get("command") or "").strip()
            directory = str(args.get("workdir") or "")
            # JS 中的变量名和相对路径不是已解析的 cwd，只有两个绝对路径才能排除匹配。
            if asked == clip_text(command, 4000) and (not cwd or not directory.startswith("/") or directory == cwd):
                fallback = fallback or candidate
        row = row or fallback

    # 2. 尾页可能从命令的结束事件开始，也可能根本没有可静态提取的 JS 命令。
    if row is None:
        row = {"id": key, "kind": "tool", "time": ts, "tool": {"id": key, "name": "Bash", "input": {}}}
    pending["__execution__:" + key] = row
    tool = row["tool"]
    if command:
        tool["input"]["command"] = clip_text(command, 4000)
    if cwd:
        tool["input"]["workdir"] = cwd
    tool["summary"] = summarize_tool("Bash", tool["input"])
    exit_code = event.get("exit_code")
    status = event.get("status")
    failed = status in ("failed", "declined", "cancelled") or (type(exit_code) is int and exit_code != 0)
    result = _ANSI_RE.sub("", str(event.get("aggregated_output") or "")).strip()
    if not result and failed:
        result = "命令未获批准" if status == "declined" else f"命令失败（{exit_code if exit_code is not None else status}）"
    tool.update(result=clip_text(result, 6000) or None, done=True, is_error=failed, execution_id=key)
    if type(exit_code) is int:
        tool["exit_code"] = exit_code
    return row


def _running_cell(output: Any) -> str:
    if isinstance(output, list) and output and isinstance(output[0], dict):
        output = output[0].get("text")
    if isinstance(output, str) and (match := re.match(r"^Script running with cell ID (\S+)", output)):
        return match[1]
    return ""


def parse_codex_chunk(
    raw: bytes,
    pending_tools: dict[str, dict[str, Any]],
    settings: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    emitted: set[str] = set()
    for line in raw.splitlines():
        if not line.strip():
            continue
        if (
            b'"response_item"' not in line
            and b'"turn_aborted"' not in line
            and b'"compacted"' not in line
            and b'"CommandExecution"' not in line
            and b'"turn_context"' not in line
            and b'"thread_settings_applied"' not in line
            and b'"session_meta"' not in line
        ):
            continue
        try:
            obj = json.loads(line.decode("utf-8", errors="replace"))
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        record: dict[str, Any] = obj
        rec_type = record.get("type")
        data = record.get("payload")
        if not isinstance(data, dict):
            continue
        payload: dict[str, Any] = data
        ts = record.get("timestamp")
        item_id = str(payload.get("id") or _hash_id("codex", line))

        if rec_type == "session_meta":
            if settings is not None:
                if payload.get("cwd"):
                    settings["cwd"] = str(payload["cwd"])
                git_info = payload.get("git")
                if isinstance(git_info, dict) and git_info.get("branch"):
                    settings["git_branch"] = str(git_info["branch"])
            continue

        if rec_type == "turn_context":
            if settings is not None:
                settings.update(_codex_settings(payload))
            continue

        if rec_type == "compacted":
            items.append({"id": item_id, "kind": "notice", "time": ts, "text": "上下文已压缩"})
            continue

        if rec_type == "event_msg":
            ev_type = payload.get("type")
            if ev_type == "turn_aborted":
                items.append({"id": item_id, "kind": "notice", "time": ts, "text": "本轮已中断"})
            elif ev_type == "thread_settings_applied" and settings is not None:
                settings.update(_codex_settings(payload))
            elif ev_type == "item_completed":
                ev_item = payload.get("item")
                if isinstance(ev_item, dict) and ev_item.get("type") == "CommandExecution":
                    completed = _codex_command_completed(ev_item, pending_tools, item_id, ts)
                    if completed["id"] not in emitted:
                        emitted.add(completed["id"])
                        items.append(completed)
                    if ev_item.get("status") == "declined":
                        items.append({"id": item_id + ":declined", "kind": "notice", "time": ts, "text": "命令未获批准"})
            continue

        if rec_type != "response_item":
            continue
        ptype = payload.get("type")
        if ptype == "message":
            role = payload.get("role")
            if role not in {"user", "assistant"}:
                continue
            raw_parts = payload.get("content")
            parts: list[Any] = raw_parts if isinstance(raw_parts, list) else []
            texts = [
                str(p.get("text") or "")
                for p in parts
                if isinstance(p, dict) and p.get("type") in {"input_text", "output_text"}
            ]
            body = "\n".join(texts).strip()
            if role == "user":
                stripped = body.lstrip()
                if stripped.startswith(_CODEX_SYS_PREFIXES) or (
                    stripped.startswith("Host notice:") and ">>> RETAINED USER INSTRUCTIONS START" in stripped
                ):
                    continue
                images = _merge_attached_images(
                    body,
                    [
                        str(p.get("image_url"))
                        for p in parts
                        if isinstance(p, dict) and p.get("type") == "input_image" and isinstance(p.get("image_url"), str)
                    ],
                )
                if body or images:
                    row: dict[str, Any] = {"id": item_id, "kind": "user", "time": ts, "text": body}
                    if images:
                        row["images"] = images
                    items.append(row)
            elif body and not _is_codex_guardian_json(body):
                cleaned_body = _clean_codex_assistant_text(body)
                if cleaned_body:
                    items.append({"id": item_id, "kind": "assistant", "time": ts, "text": cleaned_body})
        elif ptype == "reasoning":
            raw_summary = payload.get("summary")
            summary: list[Any] = raw_summary if isinstance(raw_summary, list) else []
            text = "\n\n".join(str(s.get("text") or "") for s in summary if isinstance(s, dict)).strip()
            if text:
                items.append({"id": item_id, "kind": "thinking", "time": ts, "text": clip_text(text, 8000)})
        elif ptype in {"function_call", "custom_tool_call", "local_shell_call"}:
            call_id = str(payload.get("call_id") or item_id)
            raw_name = str(payload.get("name") or "")
            if ptype == "function_call" and raw_name == "wait":
                _, args = _normalize_codex_call(payload)
                waiting = pending_tools.pop(f"__running__:{args.get('cell_id')}", None)
                if waiting:
                    pending_tools[f"__wait__:{call_id}"] = waiting
                continue
            if ptype == "custom_tool_call" and raw_name == "exec":
                code_str = str(payload.get("input") or "")
                sub_calls, pure_poll = _extract_codex_js_calls(code_str)
                if pure_poll:
                    continue
                if sub_calls:
                    sub_ids: list[str] = []
                    for idx, (sname, sargs) in enumerate(sub_calls):
                        sub_id = f"{call_id}#{idx}"
                        sub_item_id = f"{item_id}#{idx}"
                        tool_item: dict[str, Any] = {
                            "id": sub_item_id,
                            "kind": "tool",
                            "time": ts,
                            "tool": {
                                "id": sub_id,
                                "name": sname,
                                "summary": summarize_tool(sname, sargs),
                                "input": clean_input_obj(sargs),
                                "done": False,
                            },
                        }
                        if sname == "apply_patch" and isinstance(sargs.get("patch"), str):
                            tool_item["tool"]["diff"] = _patch_to_unified_diff(sargs["patch"])
                        if sargs.get("sandbox_permissions") == "require_escalated":
                            why = sargs.get("justification") or tool_item["tool"]["summary"] or ""
                            items.append({
                                "id": sub_item_id + ":ask", "kind": "notice", "time": ts,
                                "text": clip_text(f"请求额外权限 {why}".strip(), 500),
                            })
                        pending_tools[sub_id] = tool_item
                        sub_ids.append(sub_id)
                        emitted.add(sub_item_id)
                        items.append(tool_item)
                    pending_tools[f"__cell__:{call_id}"] = {"sub_ids": sub_ids}
                    continue
            tname, targs = _normalize_codex_call(payload)
            tool_item = {
                "id": item_id,
                "kind": "tool",
                "time": ts,
                "tool": {
                    "id": call_id,
                    "name": tname,
                    "summary": summarize_tool(tname, targs),
                    "input": clean_input_obj(targs),
                    "done": False,
                },
            }
            if tname == "apply_patch" and isinstance(targs.get("patch"), str):
                tool_item["tool"]["diff"] = _patch_to_unified_diff(targs["patch"])
            pending_tools[call_id] = tool_item
            emitted.add(item_id)
            items.append(tool_item)
        elif ptype in {"function_call_output", "custom_tool_call_output"}:
            call_id = str(payload.get("call_id") or "")
            out = payload.get("output")
            waited = pending_tools.pop(f"__wait__:{call_id}", None)
            if waited:
                call_id = waited["call_id"]
            running = _running_cell(out)
            if running:
                pending_tools[f"__running__:{running}"] = {"call_id": call_id}
                continue
            cell_ref = pending_tools.get(f"__cell__:{call_id}")
            if cell_ref and isinstance(cell_ref.get("sub_ids"), list):
                entries, plain, script_failed = _parse_codex_cell_output(out)
                sub_ids = cell_ref["sub_ids"]
                for idx, sid in enumerate(sub_ids):
                    sub_item = pending_tools.get(sid)
                    if not sub_item or not isinstance(sub_item.get("tool"), dict):
                        continue
                    tool_obj = sub_item["tool"]
                    if tool_obj.get("execution_id"):
                        continue  # CommandExecution 已给出退出码，不能被 JS 摘要覆盖。
                    if idx < len(entries):
                        ent = entries[idx]
                        out_txt = _ANSI_RE.sub("", str(ent.get("output") or ent.get("error") or "")).strip()
                        ec = ent.get("exit_code")
                        if type(ec) is int:
                            tool_obj["exit_code"] = ec
                        if (
                            tool_obj["name"] == "Bash" and ent.get("session_id") is not None
                            and ec is None and not (script_failed or payload.get("is_error") or ent.get("error"))
                        ):
                            tool_obj["process_id"] = str(ent["session_id"])
                            tool_obj.update(done=False, result=clip_text(out_txt, 6000) or None)
                            if sub_item["id"] not in emitted:
                                emitted.add(sub_item["id"])
                                items.append(sub_item)
                            continue
                        failed = script_failed or bool(payload.get("is_error")) or bool(ent.get("error")) or (isinstance(ec, int) and ec != 0)
                        if tool_obj.get("name") == "apply_patch" and not out_txt and not failed:
                            # Show clean unified diff as result for apply_patch!
                            diff_txt = tool_obj.get("diff") or ""
                            tool_obj["result"] = clip_text(diff_txt, 6000) if diff_txt else "已应用修改"
                        elif out_txt:
                            tool_obj["result"] = clip_text(out_txt, 6000)
                        elif not tool_obj.get("result"):
                            tool_obj["result"] = None
                        tool_obj["is_error"] = failed
                    elif not tool_obj.get("done"):
                        if (
                            tool_obj.get("name") == "Bash" and not script_failed and not payload.get("is_error")
                            and (not plain or waited)
                        ):
                            continue
                        if tool_obj.get("name") == "apply_patch" and not script_failed:
                            diff_txt = tool_obj.get("diff") or ""
                            tool_obj["result"] = clip_text(diff_txt, 6000) if diff_txt else "已应用修改"
                        elif plain:
                            tool_obj["result"] = clip_text(plain, 6000)
                        tool_obj["is_error"] = script_failed or bool(payload.get("is_error"))
                    tool_obj["done"] = True
                    if sub_item["id"] not in emitted:
                        emitted.add(sub_item["id"])
                        items.append(sub_item)
                continue

            found_codex_tool = pending_tools.get(call_id)
            if not found_codex_tool or not isinstance(found_codex_tool.get("tool"), dict):
                continue
            tool_item = found_codex_tool
            if tool_item["tool"].get("execution_id"):
                continue
            entries, plain, script_failed = _parse_codex_cell_output(out)
            if entries:
                ent = entries[0]
                text = _ANSI_RE.sub("", str(ent.get("output") or ent.get("error") or "")).strip()
                ec = ent.get("exit_code")
                if type(ec) is int:
                    tool_item["tool"]["exit_code"] = ec
                if (
                    tool_item["tool"]["name"] == "Bash" and ent.get("session_id") is not None
                    and ec is None and not (script_failed or payload.get("is_error") or ent.get("error"))
                ):
                    tool_item["tool"].update(done=False, result=clip_text(text, 6000) or None, process_id=str(ent["session_id"]))
                    if tool_item["id"] not in emitted:
                        emitted.add(tool_item["id"])
                        items.append(tool_item)
                    continue
                failed = script_failed or bool(payload.get("is_error")) or bool(ent.get("error")) or (isinstance(ec, int) and ec != 0)
            else:
                text = plain
                failed = script_failed or bool(payload.get("is_error")) or _extract_mcp_is_error(out)
            tool_item["tool"]["is_error"] = failed
            if not failed and text:
                _attach_visual_design_markers(tool_item["tool"], text)
            if tool_item["tool"].get("name") == "apply_patch" and not text and not failed:
                diff_txt = tool_item["tool"].get("diff") or ""
                tool_item["tool"]["result"] = clip_text(diff_txt, 6000) if diff_txt else "已应用修改"
            else:
                tool_item["tool"]["result"] = clip_text(text, 6000) if text else None
            tool_item["tool"]["is_error"] = failed
            tool_item["tool"]["done"] = True
            if tool_item["id"] not in emitted:
                emitted.add(tool_item["id"])
                items.append(tool_item)
    return items


def _decode_agy_arg(value: Any) -> Any:
    """Agy transcript 里的 tool_calls[].args 值常被双重 JSON 编码（如 `"\"/path\""`），逐项解包。"""
    if not isinstance(value, str):
        return value
    s = value.strip()
    if len(s) >= 2 and ((s[0] == '"' and s[-1] == '"') or (s[0] in "{[" and s[-1] in "}]") or s in {"true", "false", "null"}):
        try:
            decoded = json.loads(s)
            if isinstance(decoded, str) and len(decoded) >= 2 and decoded[0] == '"' and decoded[-1] == '"':
                try:
                    return json.loads(decoded)
                except json.JSONDecodeError:
                    return decoded
            return decoded
        except json.JSONDecodeError:
            if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
                return s[1:-1]
    return value


def _normalize_agy_call(raw_name: str, raw_args: Any) -> tuple[str, dict[str, Any], str | None]:
    decoded: dict[str, Any] = {}
    if isinstance(raw_args, dict):
        for k, v in raw_args.items():
            decoded[str(k)] = _decode_agy_arg(v)
    elif isinstance(raw_args, str) and raw_args.strip():
        val = _decode_agy_arg(raw_args)
        decoded = val if isinstance(val, dict) else {"input": val}

    action_summary = ""
    for sk in ("toolAction", "toolSummary"):
        sv = decoded.pop(sk, None)
        if isinstance(sv, str) and sv.strip() and not action_summary:
            action_summary = sv.strip()

    low = raw_name.strip().lower()
    if low == "call_mcp_tool" and isinstance(decoded.get("ToolName"), str) and decoded["ToolName"].strip():
        server = str(decoded.get("ServerName") or "").strip()
        tool_name = decoded["ToolName"].strip()
        norm_name = f"{server}: {tool_name}" if server else tool_name
        inner_args = decoded.get("Arguments")
        if isinstance(inner_args, dict):
            decoded = dict(inner_args)
    else:
        norm_name = _AGY_TOOL_ALIASES.get(low, raw_name or "tool")
    if norm_name == "Bash":
        cmd = decoded.get("CommandLine") or decoded.get("command") or decoded.get("cmd") or ""
        if isinstance(cmd, str) and cmd:
            decoded.setdefault("command", cmd)
    elif norm_name in {"Read", "Write", "Edit", "MultiEdit"}:
        path = decoded.get("AbsolutePath") or decoded.get("TargetFile") or decoded.get("Path") or decoded.get("file_path") or ""
        if isinstance(path, str) and path:
            decoded.setdefault("path", path)
    summary = clip_text(" ".join(action_summary.split()), 140) if action_summary else summarize_tool(norm_name, decoded)
    return norm_name, decoded, summary


def _extract_agy_user_text(raw_content: str, settings: dict[str, Any] | None = None) -> str:
    if settings is not None:
        mm = _AGY_MODEL_CHANGE_RE.search(raw_content)
        if mm:
            settings["model_label"] = mm.group(1).strip()
    m = _USER_REQ_RE.search(raw_content)
    if m:
        return m.group(1).strip()
    m_open = _USER_REQ_OPEN_RE.search(raw_content)
    if m_open:
        return _AGY_META_STRIP_RE.sub("", m_open.group(1)).strip()
    return _AGY_META_STRIP_RE.sub("", raw_content).strip()


_AGY_CUT = re.compile(r"<truncated [0-9]+ bytes>")


def _agy_strings(record: dict[str, Any]) -> dict[str, str]:
    """仅比较 Agy 会裁短的正文字段和工具参数。"""
    fields = {k: v for k in ("content", "thinking", "error") if isinstance(v := record.get(k), str) and v}
    raw_calls = record.get("tool_calls")
    calls: list[Any] = raw_calls if isinstance(raw_calls, list) else []
    for idx, entry in enumerate(calls):
        if not isinstance(entry, dict):
            continue
        call: dict[str, Any] = entry
        if isinstance(call.get("args"), dict):
            args: dict[str, Any] = call["args"]
            for k, v in args.items():
                if isinstance(v, str) and v:
                    fields[f"{idx}/{call.get('name')}/{k}"] = v
    return fields


def _agy_truncated(record: dict[str, Any]) -> bool:
    return bool(record.get("truncated_fields")) or any(_AGY_CUT.search(v) for v in _agy_strings(record).values())


def _agy_record(line: bytes) -> dict[str, Any] | None:
    try:
        value = json.loads(line.decode("utf-8", errors="replace"))
    except json.JSONDecodeError:
        return None
    if not isinstance(value, dict):
        return None
    record: dict[str, Any] = value
    return record if type(record.get("step_index")) is int else None


def agy_truncated_steps(raw: bytes) -> list[int]:
    """本地和 SSH 只读取本次增量中可能被截断的步骤。"""
    steps: set[int] = set()
    for line in raw.splitlines():
        if b'"truncated_fields"' not in line and b'truncated ' not in line:
            continue
        record = _agy_record(line)
        if record and _agy_truncated(record):
            steps.add(record["step_index"])
    return sorted(steps)


def _agy_full_matches(compact: dict[str, Any], full: dict[str, Any]) -> bool:
    """回退会复用步骤号，仅在时间与可见片段相符时使用完整副本。"""
    if full.get("step_index") != compact["step_index"] or full.get("type") != compact.get("type"):
        return False
    if full.get("status") and compact.get("status") and full["status"] != compact["status"]:
        return False
    created, other = compact.get("created_at"), full.get("created_at")
    if created and other and created != other:
        # 同一时间可以分别以秒和毫秒写入。拒绝明显来自别轮的副本。
        a, b = _parse_agy_iso_ms(created), _parse_agy_iso_ms(other)
        if not a or not b or abs(a - b) >= 1000:
            return False
    whole = _agy_strings(full)
    matched = False
    for key, part in _agy_strings(compact).items():
        text = whole.get(key, "")
        pieces = _AGY_CUT.split(part, maxsplit=1)
        prefix = pieces[0].rstrip("\r\n\ufffd")
        suffix = pieces[1].lstrip("\r\n\ufffd") if len(pieces) > 1 else ""
        if not text.startswith(prefix) or not text.endswith(suffix):
            return False
        matched |= bool(prefix or suffix)
    return matched or bool(created and created == other)


def load_agy_full_map(transcript_path: Path, steps: set[int]) -> dict[int, dict[str, Any]]:
    """逐行扫描所需的完整步骤；一条坏记录不影响其后的有效行。"""
    full_file = transcript_path.with_name("transcript_full.jsonl")
    by_step: dict[int, dict[str, Any]] = {}
    try:
        with full_file.open("rb") as stream:
            for line in stream:
                if not line.endswith(b"\n"):
                    break
                head = re.match(rb'^\s*\{\s*"step_index"\s*:\s*(\d+)\b', line)
                if head and int(head[1]) not in steps:
                    continue
                record = _agy_record(line)
                if record and record["step_index"] in steps:
                    by_step[record["step_index"]] = record
    except FileNotFoundError:
        return {}
    return by_step


def _apply_agy_result(item: dict[str, Any], rec: dict[str, Any]) -> None:
    """工具进度与最终结果更新同一行，并保留失败原因。"""
    tool = item["tool"]
    status = rec.get("status")
    pieces = [str(rec.get("content") or "").strip(), str(rec.get("error") or "").strip()]
    cleaned = _AGY_TS_HEADER_RE.sub("", _ANSI_RE.sub("", "\n".join(dict.fromkeys(filter(None, pieces))))).strip()
    failed = status in ("ERROR", "FAILED", "CANCELLED", "CANCELED") or bool(rec.get("error"))
    tool.update(done=status != "RUNNING", is_error=failed, result=clip_text(cleaned, 6000) or None)
    if tool["done"] and not failed and cleaned:
        _attach_visual_design_markers(tool, cleaned)


def _agy_late_updates(
    waiting: dict[int, dict[str, Any]],
    pending: dict[str, dict[str, Any]],
    full_map: dict[int, dict[str, Any]],
) -> list[dict[str, Any]]:
    """原始步骤晚到时仅更新已有项；不重复消费工具队列或恢复过期模型。"""
    updates: dict[str, dict[str, Any]] = {}
    for step, entry in list(waiting.items()):
        full = full_map.get(step)
        if not full or not _agy_full_matches(entry["compact"], full):
            continue
        del waiting[step]
        if full.get("type") in _AGY_RESULT_RECORD_TYPES:
            previous = pending.get(entry.get("tool_id", ""))
            if previous:
                _apply_agy_result(previous, full)
                updates[previous["id"]] = previous
            continue
        # 只投影该步骤。工具的返回值可能已经落到原卡片。
        for row in parse_agy_chunk(json.dumps(full).encode(), {}):
            previous = pending.get(row["id"])
            if row["kind"] == "tool" and previous:
                for key in ("name", "input", "summary"):
                    previous["tool"][key] = row["tool"][key]
                row = previous
            updates[row["id"]] = row
    return list(updates.values())


def parse_agy_chunk(
    raw: bytes,
    pending_tools: dict[str, dict[str, Any]],
    transcript_path: Path | None = None,
    settings: dict[str, Any] | None = None,
    full_map_override: dict[int, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    # Keep active FIFO strictly scoped to the latest PLANNER_RESPONSE step (借鉴 Alma EKr).
    fifo_holder = pending_tools.setdefault("__agy_fifo__", {"list": []})
    fifo: list[dict[str, Any]] = fifo_holder["list"]
    full_map: dict[int, dict[str, Any]] | None = full_map_override
    emitted: set[str] = set()
    last_step_holder = pending_tools.setdefault("__agy_last_step__", {"step": -1})

    records = [record for line in raw.splitlines() if (record := _agy_record(line))]

    # Drop superseded steps on rewind (keep latest occurrence of any rewound step_index).
    kept: list[dict[str, Any]] = []
    min_step: int | None = None
    for rec in reversed(records):
        st = int(rec["step_index"])
        if min_step is not None and st >= min_step:
            continue
        min_step = st
        kept.append(rec)
    kept.reverse()

    # 1. 回退可能发生在两批增量之间，旧步骤不再接收迟到的回执。
    waiting: dict[int, dict[str, Any]] = last_step_holder.setdefault("waiting", {})
    if kept and kept[0]["step_index"] <= last_step_holder["step"]:
        last_step_holder["rewound"] = True
        waiting.clear()
        fifo.clear()

    # 2. 先修正上一批的显示，再处理新步骤，保持同一工具的队列位置。
    truncated = {int(r["step_index"]) for r in kept if _agy_truncated(r)}
    if (truncated or waiting) and full_map is None and transcript_path:
        full_map = load_agy_full_map(transcript_path, truncated | set(waiting))
    if waiting and full_map:
        items.extend(_agy_late_updates(waiting, pending_tools, full_map))
        emitted.update(i["id"] for i in items)

    for rec in kept:
        step = int(rec["step_index"])
        if step in truncated:
            full = (full_map or {}).get(step)
            if full and _agy_full_matches(rec, full):
                rec = full
            else:
                # 仅缓存最近的紧凑记录；更早的记录由历史翻页重新读取。
                waiting[step] = {"compact": rec}
                if len(waiting) > 16:
                    del waiting[next(iter(waiting))]
        last_step_holder["step"] = step
        mid = f"agy:{step}"
        ts = rec.get("created_at")
        rtype = str(rec.get("type") or "")

        if rtype == "USER_INPUT":
            fifo.clear()
            raw_content = str(rec.get("content") or "")
            text = _extract_agy_user_text(raw_content, settings)
            images = _merge_attached_images(
                text,
                re.findall(r"^\s*-\s+(/[^\s]+\.(?:png|jpe?g|webp|gif))\s*$", raw_content, re.MULTILINE | re.IGNORECASE),
            )
            if text or images:
                row: dict[str, Any] = {"id": mid, "kind": "user", "time": ts, "text": text}
                if images:
                    row["images"] = images
                items.append(row)
        elif rtype == "PLANNER_RESPONSE":
            fifo.clear()
            if settings is not None and isinstance(rec.get("model"), str) and rec["model"].strip():
                settings["model"] = rec["model"].strip()
            thinking = str(rec.get("thinking") or "").strip()
            if thinking:
                items.append({"id": f"{mid}:thinking", "kind": "thinking", "time": ts, "text": clip_text(thinking, 8000)})
            content = str(rec.get("content") or "").strip()
            if content:
                items.append({"id": mid, "kind": "assistant", "time": ts, "text": content})
            raw_tcalls = rec.get("tool_calls")
            tcalls: list[Any] = raw_tcalls if isinstance(raw_tcalls, list) else []
            for idx, call in enumerate(tcalls):
                if not isinstance(call, dict):
                    continue
                raw_tname = str(call.get("name") or "tool")
                norm_name, decoded_args, summary = _normalize_agy_call(raw_tname, call.get("args"))
                tid = f"{mid}:{idx}"
                tool_item = {
                    "id": tid,
                    "kind": "tool",
                    "time": ts,
                    "tool": {
                        "id": tid,
                        "name": norm_name,
                        "summary": summary,
                        "input": clean_input_obj(decoded_args),
                        "done": False,
                    },
                }
                fifo.append(tool_item)
                pending_tools[tid] = tool_item
                emitted.add(tid)
                items.append(tool_item)
        elif rtype in _AGY_RESULT_RECORD_TYPES:
            if not fifo:
                continue
            is_running_step = rec.get("status") == "RUNNING"
            tool_item = fifo[0] if is_running_step else fifo.pop(0)
            # 后续进度取代之前的进度，迟到的完整 RUNNING 不可覆盖 DONE。
            for old_step, entry in list(waiting.items()):
                if entry.get("tool_id") == tool_item["id"]:
                    del waiting[old_step]
            if step in waiting:
                waiting[step]["tool_id"] = tool_item["id"]
            _apply_agy_result(tool_item, rec)
            if tool_item["id"] not in emitted:
                emitted.add(tool_item["id"])
                items.append(tool_item)
        elif rtype == "ERROR_MESSAGE":
            fifo.clear()
            err = str(rec.get("error") or rec.get("content") or "").strip()
            if err:
                items.append({"id": mid, "kind": "notice", "time": ts, "text": clip_text(err, 2000)})
        elif rtype == "CHECKPOINT":
            items.append({"id": mid, "kind": "notice", "time": ts, "text": "上下文已压缩"})
    return items


_CLAUDE_TEAM = re.compile(r'<teammate-message\b([^>]*)>(.*?)</teammate-message>', re.DOTALL)
_CLAUDE_REMINDER = re.compile(r"<system-reminder>.*?</system-reminder>", re.DOTALL)


def _is_json_object(value: object) -> TypeGuard[dict[str, Any]]:
    return isinstance(value, dict)


def _claude_tag(text: str, tag: str) -> str:
    match = re.search(rf"<{tag}>(.*?)</{tag}>", text, re.DOTALL)
    return html.unescape(match[1]).strip() if match else ""


def _claude_team_report(attrs: str, body: str) -> str:
    """队友的正文可能是纯文本，也可能是 Claude 的结构化通知。"""
    sender = re.search(r'\bteammate_id="([^"]*)"', attrs)
    name = html.unescape(sender[1]) if sender else ""
    if body.startswith("{"):
        try:
            data = json.loads(body)
        except json.JSONDecodeError:
            data = None
        if _is_json_object(data):
            if not name and isinstance(data.get("from"), str):
                name = data["from"]
            for key in ("result", "message", "content", "text", "summary", "reason", "subject", "type"):
                value = data.get(key)
                if isinstance(value, str) and value.strip():
                    body = value.strip()
                    break
    return f"[队友 {name}] {body}" if name else f"[队友] {body}"


def _claude_input(text: str, uid: str, ts: Any, *, queued: bool = False) -> list[dict[str, Any]]:
    """Claude 把后台回执、跨会话消息和本地命令都写在 user 行，只有人的输入算作指令。"""
    text = _CLAUDE_REMINDER.sub("", text).strip()
    row: dict[str, Any] = {"id": uid, "kind": "notice", "time": ts}

    # 1. 只识别行首的协议封装，保留用户引用标签的普通句子。
    if text.startswith("<task-notification>"):
        if queued:
            return []
        summary = _claude_tag(text, "summary") or _claude_tag(text, "status")
        result = _claude_tag(text, "result")
        task = _claude_tag(text, "task-id")
        label = f"[后台任务 {task}]" if task else "[后台任务]"
        body = "\n".join(part for part in (summary, result) if part)
        return [{**row, "text": clip_text(f"{label} {body}".strip(), 8000)}]
    team = text.removeprefix("Another Claude session sent a message:").lstrip()
    if team.startswith("<teammate-message"):
        if queued:
            return []
        return [
            {**row, "id": f"{uid}:team:{i}", "text": clip_text(_claude_team_report(m[1], m[2].strip()), 8000)}
            for i, m in enumerate(_CLAUDE_TEAM.finditer(team))
        ]
    if text.startswith(("<command-name>", "<command-message>", "<local-command-")):
        command = _claude_tag(text, "command-name")
        args = _claude_tag(text, "command-args")
        output = _claude_tag(text, "local-command-stdout") or _claude_tag(text, "local-command-stderr")
        records: list[dict[str, Any]] = []
        if command:
            records.append({**row, "text": f"/{command.lstrip('/')} {args}".rstrip()})
        if output:
            records.append({**row, "id": uid + ":out", "text": clip_text(_ANSI_RE.sub("", output), 8000)})
        return records
    if text.startswith("[Request interrupted"):
        return [{**row, "text": "用户中断了请求"}]
    if text.startswith(("<bash-input>", "<bash-stdout>", "<bash-stderr>", "<user-prompt-submit-hook>")):
        return [{**row, "text": clip_text(_ANSI_RE.sub("", text), 8000)}]

    # 2. 普通输入与排队后已被吸收的补充要求共用原有消息表示。
    images = _merge_attached_images(text, [])
    if not text and not images:
        return []
    row.update(kind="user", text=text)
    if images:
        row["images"] = images
    if queued:
        row["queued"] = True
    return [row]


def _claude_system(rec: dict[str, Any], uid: str, ts: Any) -> list[dict[str, Any]]:
    """仅保留人能看到的本地命令、警告和离开期间的摘要。"""
    raw = rec.get("content")
    if not isinstance(raw, str):
        return []
    subtype = rec.get("subtype")
    if subtype == "local_command":
        return [row for row in _claude_input(raw, uid, ts) if row["kind"] == "notice"]
    if subtype == "away_summary":
        raw = raw.strip().removesuffix("(disable recaps in /config)")
    elif subtype != "informational" or rec.get("level") not in ("warning", "error"):
        return []
    text = _ANSI_RE.sub("", raw).strip()
    return [{"id": uid, "kind": "notice", "time": ts, "text": clip_text(text, 8000)}] if text else []


def _finish_claude_task(text: str, pending: dict[str, dict[str, Any]]) -> dict[str, Any] | None:
    """只使用匹配调用的内联结果，不打开事件中的 output-file 路径。"""
    source = pending.get(_claude_tag(text, "tool-use-id"))
    if not source or not source["tool"].get("background"):
        return None
    status = _claude_tag(text, "status")
    if status not in ("completed", "failed", "killed", "cancelled", "stopped"):
        return None
    result = _claude_tag(text, "result") or _claude_tag(text, "summary")
    source["tool"].update(done=True, is_error=status != "completed", result=clip_text(result, 6000))
    source["tool"].pop("task_summary", None)
    return source


def parse_claude_chunk(
    raw: bytes,
    pending_tools: dict[str, dict[str, Any]],
    settings: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """解析 Claude 主会话，异步委托由后续同一 tool-use-id 的回执结算。"""
    items: list[dict[str, Any]] = []
    emitted: set[str] = set()
    for line in raw.splitlines():
        if not any(key in line for key in (
            b'"message"', b'"queued_command"', b'"local_command"', b'"informational"', b'"away_summary"',
        )):
            continue
        try:
            rec = json.loads(line.decode("utf-8", errors="replace"))
        except json.JSONDecodeError:
            continue
        if not _is_json_object(rec) or rec.get("isMeta") or rec.get("isSidechain"):
            continue
        rtype = rec.get("type")
        uid = str(rec.get("uuid") or _hash_id("cl", line))
        ts = rec.get("timestamp")
        if rec.get("isCompactSummary"):
            items.append({"id": uid, "kind": "notice", "time": ts, "text": "上下文已压缩"})
            continue
        if rec.get("isVisibleInTranscriptOnly"):
            continue
        if rtype == "system":
            items.extend(_claude_system(rec, uid, ts))
            continue
        if rtype == "attachment":
            attachment = rec.get("attachment")
            if not _is_json_object(attachment) or attachment.get("type") != "queued_command":
                continue
            origin = attachment.get("origin")
            if origin and (not _is_json_object(origin) or origin.get("kind") != "human"):
                continue
            if attachment.get("commandMode") not in (None, "", "prompt"):
                continue
            content = attachment.get("prompt")
        elif rtype in ("user", "assistant") and _is_json_object(msg := rec.get("message")):
            if settings is not None and rtype == "assistant" and isinstance(msg.get("model"), str) and msg["model"].strip():
                settings["model"] = msg["model"].strip()
            content = msg.get("content")
        else:
            continue
        parts: list[Any] = [{"type": "text", "text": content}] if isinstance(content, str) else (content if isinstance(content, list) else [])
        user_text: list[str] = []
        has_image = False
        for idx, p in enumerate(parts):
            if not _is_json_object(p):
                continue
            pid = f"{uid}:{idx}" if idx else uid
            ptype = p.get("type")
            if rtype in ("user", "attachment") and ptype == "text":
                user_text.append(str(p.get("text") or ""))
            elif rtype in ("user", "attachment") and ptype == "image":
                has_image = True
            elif rtype == "assistant" and ptype == "text":
                text = str(p.get("text") or "").strip()
                if text:
                    items.append({"id": pid, "kind": "assistant", "time": ts, "text": text})
            elif rtype == "assistant" and ptype == "thinking":
                text = str(p.get("thinking") or "").strip()
                if text:
                    items.append({"id": pid, "kind": "thinking", "time": ts, "text": clip_text(text, 8000)})
            elif rtype == "assistant" and ptype == "tool_use":
                tid = str(p.get("id") or pid)
                tname = str(p.get("name") or "tool")
                raw_targs = p.get("input")
                targs: dict[str, Any] = raw_targs if isinstance(raw_targs, dict) else {}
                tool_item: dict[str, Any] = {
                    "id": pid,
                    "kind": "tool",
                    "time": ts,
                    "tool": {"id": tid, "name": tname, "summary": summarize_tool(tname, targs), "input": clean_input_obj(targs), "done": False},
                }
                pending_tools[tid] = tool_item
                emitted.add(pid)
                items.append(tool_item)
            elif rtype == "user" and ptype == "tool_result":
                tid = str(p.get("tool_use_id") or "")
                found_tool = pending_tools.get(tid)
                if not found_tool:
                    continue
                tool_item = found_tool
                meta = rec.get("toolUseResult")
                if (
                    tool_item["tool"]["name"] in ("Agent", "Task") and _is_json_object(meta)
                    and (meta.get("isAsync") is True or meta.get("status") == "async_launched")
                ):
                    tool_item["tool"]["background"] = True
                    continue
                rc: Any = p.get("content")
                if isinstance(rc, str):
                    text = rc
                elif isinstance(rc, list):
                    text = "\n".join(str(x.get("text") or "") for x in rc if _is_json_object(x))
                else:
                    text = ""
                tool_item["tool"]["result"] = clip_text(_ANSI_RE.sub("", text).strip(), 6000) or None
                tool_item["tool"]["is_error"] = bool(p.get("is_error"))
                tool_item["tool"]["done"] = True
                tool_item["tool"].pop("task_summary", None)
                if tool_item["id"] not in emitted:
                    emitted.add(tool_item["id"])
                    items.append(tool_item)
        if user_text or has_image:
            text = "\n".join(user_text).strip() or ("[图片]" if has_image else "")
            if rtype == "user" and text.startswith("<task-notification>"):
                finished = _finish_claude_task(text, pending_tools)
                if finished and finished["id"] not in emitted:
                    items.append(finished)
                    emitted.add(finished["id"])
            items.extend(_claude_input(text, uid, ts, queued=rtype == "attachment"))
    return items


def parse_transcript_chunk(
    agent: str,
    raw: bytes,
    pending_tools: dict[str, dict[str, Any]],
    transcript_path: Path | None = None,
    settings: dict[str, Any] | None = None,
    full_map_override: dict[int, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    a = agent.lower()
    if a == "codex":
        return parse_codex_chunk(raw, pending_tools, settings)
    if a == "agy":
        return parse_agy_chunk(raw, pending_tools, transcript_path, settings, full_map_override)
    if a == "claude":
        return parse_claude_chunk(raw, pending_tools, settings)
    return []


_GENERIC_TITLE_RE = re.compile(
    r"^(?:\d+|pane[-_ ]?\d+|tab[-_ ]?\d+|claude(?:\s+code)?|codex|agy|antigravity|shell|bash|zsh|fish|sh)$",
    re.IGNORECASE,
)
_XML_BLOCK_NOISE_RE = re.compile(
    r"<(?:command-name|command-message|command-args|local-command-[a-z-]+|system-reminder|environment_context|permissions|collaboration_mode|INSTRUCTIONS)[^>]*>.*?</(?:command-name|command-message|command-args|local-command-[a-z-]+|system-reminder|environment_context|permissions|collaboration_mode|INSTRUCTIONS)>",
    re.DOTALL | re.IGNORECASE,
)
_IMAGE_REF_RE = re.compile(r"\[Image #\d+\]", re.IGNORECASE)
_SESSION_META_CACHE: dict[tuple[str, int, int], dict[str, str]] = {}
_AGY_SUMMARY_DB_CACHE: dict[str, tuple[int, int, dict[str, str]]] = {}
_AGY_META_JSON_CACHE: dict[str, tuple[int, int, dict[str, str]]] = {}


def _agy_summary_titles_from_db(db_path: Path) -> dict[str, str]:
    try:
        st = db_path.stat()
    except OSError:
        return {}
    key = str(db_path)
    cached = _AGY_SUMMARY_DB_CACHE.get(key)
    if cached and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
        return cached[2]
    mapping: dict[str, str] = {}
    con: sqlite3.Connection | None = None
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=1.0)
        rows = con.execute("SELECT conversation_id, title, preview FROM conversation_summaries").fetchall()
        for cid, raw_title, raw_preview in rows:
            if not isinstance(cid, str) or not cid.strip():
                continue
            cleaned = _clean_derived_title(str(raw_title or "")) or _clean_derived_title(str(raw_preview or ""))
            if cleaned:
                mapping[cid.strip().lower()] = cleaned
    except Exception:
        return cached[2] if cached else {}
    finally:
        if con is not None:
            con.close()
    _AGY_SUMMARY_DB_CACHE[key] = (st.st_mtime_ns, st.st_size, mapping)
    return mapping


def _agy_titles_from_metadata_json(meta_path: Path) -> dict[str, str]:
    try:
        st = meta_path.stat()
    except OSError:
        return {}
    key = str(meta_path)
    cached = _AGY_META_JSON_CACHE.get(key)
    if cached and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
        return cached[2]
    mapping: dict[str, str] = {}
    try:
        raw = json.loads(meta_path.read_text(encoding="utf-8", errors="replace"))
        convs = raw.get("conversations") if isinstance(raw, dict) else None
        if isinstance(convs, dict):
            for cid, entry in convs.items():
                if not isinstance(cid, str) or not isinstance(entry, dict):
                    continue
                summary = entry.get("summary")
                if not isinstance(summary, dict):
                    continue
                cleaned = _clean_derived_title(str(summary.get("Title") or "")) or _clean_derived_title(
                    str(summary.get("Preview") or "")
                )
                if cleaned:
                    mapping[cid.strip().lower()] = cleaned
    except Exception:
        return cached[2] if cached else {}
    _AGY_META_JSON_CACHE[key] = (st.st_mtime_ns, st.st_size, mapping)
    return mapping


def _extract_agy_conv_and_root(path: Path) -> tuple[str, Path | None]:
    """从 .../brain/<conv_id>/.system_generated/logs/transcript.jsonl 提取 conv_id 与 agy 根目录。"""
    parts = path.parts
    for idx in range(len(parts) - 1, 0, -1):
        if parts[idx - 1] == "brain" and _SESSION_ID_RE.match(parts[idx]):
            root = Path(*parts[: idx - 1]) if idx - 1 > 0 else None
            return parts[idx].lower(), root
    return "", None


def lookup_agy_native_title(conv_id: str, roots: list[Path] | None = None) -> str:
    """从 Antigravity conversation_summaries.db / cache/conversation_metadata.json 读取原生会话标题。"""
    cid = (conv_id or "").strip().lower()
    if not cid or not _SESSION_ID_RE.match(cid):
        return ""
    search_roots = list(roots) if roots else _agy_app_roots()
    for root in search_roots:
        title = _agy_summary_titles_from_db(root / "conversation_summaries.db").get(cid, "")
        if title:
            return title
    for root in search_roots:
        title = _agy_titles_from_metadata_json(root / "cache" / "conversation_metadata.json").get(cid, "")
        if title:
            return title
    return ""


def is_generic_pane_title(title: str) -> bool:
    s = title.strip()
    return not s or bool(_GENERIC_TITLE_RE.match(s))


def _clean_derived_title(raw: str, max_len: int = 56) -> str:
    # 若为 Claude 技能斜杠命令带参数（<command-args>...</command-args>），优先抽取实际任务描述。
    cmd_args_m = re.search(r"<command-args>\s*(.*?)\s*</command-args>", raw, re.DOTALL | re.IGNORECASE)
    s = _XML_BLOCK_NOISE_RE.sub(" ", raw)
    s = re.sub(r"<pasted_content[^>]*>.*?</pasted_content>", " ", s, flags=re.DOTALL | re.IGNORECASE)
    s = re.sub(r"</?(?:USER_REQUEST|ADDITIONAL_METADATA|user_action)[^>]*>", " ", s, flags=re.IGNORECASE)
    s = _IMAGE_REF_RE.sub(" ", s)
    s = re.sub(r"<[^>]+>", " ", s)
    s = re.sub(r"^\s*(?:[•·●▪▸\-*]+)\s+", "", s)
    s = re.sub(r"\s+", " ", s).strip()
    if (not s or len(s) <= 1 or s.startswith(("/", "$"))) and cmd_args_m:
        s = re.sub(r"<[^>]+>", " ", cmd_args_m.group(1))
        s = re.sub(r"\s+", " ", s).strip()
    if not s or len(s) <= 1 or s.startswith(("/", "$")):
        return ""
    if s.startswith("[Request interrupted by user"):
        return ""
    if len(s) > max_len:
        return s[: max_len - 1].rstrip() + "…"
    return s


def extract_session_meta(agent: str, path: Path) -> dict[str, str]:
    """参考 Alma Rla/dYr：轻量提取会话标题（原生摘要 / custom-title / summary / 首条用户消息）与当前模型。"""
    try:
        st = path.stat()
    except OSError:
        return {}
    a = agent.lower()
    agy_native_title = ""
    if a == "agy":
        conv_id, agy_root = _extract_agy_conv_and_root(path)
        if conv_id:
            agy_native_title = lookup_agy_native_title(conv_id, [agy_root] if agy_root else None)

    key = (str(path), st.st_mtime_ns, st.st_size)
    cached = _SESSION_META_CACHE.get(key)
    if cached is not None:
        if agy_native_title and cached.get("title") != agy_native_title:
            return {**cached, "title": agy_native_title}
        return cached

    title = ""
    model = ""
    effort = ""
    speed = ""
    permission = ""

    if a == "claude":
        custom = ""
        summary = ""
        first_user = ""
        try:
            with path.open("rb") as f:
                scanned = 0
                max_scan = 8 * 1024 * 1024
                for raw_line in f:
                    scanned += len(raw_line)
                    if scanned > max_scan and first_user:
                        break
                    if (
                        b'"type":"user"' not in raw_line
                        and b'"type": "user"' not in raw_line
                        and b'"custom-title"' not in raw_line
                        and b'"summary"' not in raw_line
                        and b'"permissionMode"' not in raw_line
                        and b'"type":"assistant"' not in raw_line
                        and b'"type": "assistant"' not in raw_line
                    ):
                        continue
                    try:
                        rec = json.loads(raw_line.decode("utf-8", errors="replace"))
                    except json.JSONDecodeError:
                        continue
                    rtype = rec.get("type")
                    if isinstance(rec.get("permissionMode"), str) and rec["permissionMode"].strip():
                        permission = normalize_permission_mode("claude", rec["permissionMode"], strict=False)
                    if rtype == "custom-title" and isinstance(rec.get("customTitle"), str):
                        custom = rec["customTitle"].strip()
                    elif rtype == "summary" and isinstance(rec.get("summary"), str) and not summary:
                        summary = rec["summary"].strip()
                    elif rtype == "assistant" and not model:
                        msg = rec.get("message")
                        if isinstance(msg, dict) and isinstance(msg.get("model"), str) and msg["model"].strip():
                            model = msg["model"].strip()
                    elif rtype == "user" and not rec.get("isMeta") and not rec.get("isSidechain") and not first_user:
                        msg = rec.get("message")
                        content = msg.get("content") if isinstance(msg, dict) else None
                        text = ""
                        if isinstance(content, str):
                            text = content
                        elif isinstance(content, list):
                            if any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
                                continue
                            text = " ".join(str(b.get("text") or "") for b in content if isinstance(b, dict) and b.get("type") == "text")
                        cleaned = _clean_derived_title(text)
                        if cleaned:
                            first_user = cleaned
                    if first_user and model and scanned > 128 * 1024:
                        break
                # 读尾段 32KB 捕获最新 custom-title、权限模式或模型切换
                if st.st_size > scanned:
                    f.seek(max(0, st.st_size - 32 * 1024))
                    for raw_line in f.read(32 * 1024).splitlines()[1:]:
                        if b'"custom-title"' not in raw_line and b'"model"' not in raw_line and b'"permissionMode"' not in raw_line:
                            continue
                        try:
                            rec = json.loads(raw_line.decode("utf-8", errors="replace"))
                        except json.JSONDecodeError:
                            continue
                        if isinstance(rec.get("permissionMode"), str) and rec["permissionMode"].strip():
                            permission = normalize_permission_mode("claude", rec["permissionMode"], strict=False)
                        if rec.get("type") == "custom-title" and isinstance(rec.get("customTitle"), str):
                            custom = rec["customTitle"].strip()
                        elif rec.get("type") == "assistant":
                            msg = rec.get("message")
                            if isinstance(msg, dict) and isinstance(msg.get("model"), str) and msg["model"].strip():
                                model = msg["model"].strip()
        except OSError:
            return {}
        title = _clean_derived_title(custom) or _clean_derived_title(summary) or first_user
    else:
        try:
            with path.open("rb") as f:
                head = f.read(128 * 1024)
                tail = b""
                if st.st_size > 128 * 1024:
                    f.seek(max(0, st.st_size - 32 * 1024))
                    tail = f.read(32 * 1024)
        except OSError:
            return {}

        head_lines = head.decode("utf-8", errors="replace").splitlines()
        tail_lines = tail.decode("utf-8", errors="replace").splitlines()[1:] if tail else []

        if a == "codex":
            indexed_title = ""
            m_id = _CODEX_ROLLOUT_ID_RE.search(path.name)
            if m_id:
                _, name_by_id = _codex_session_index()
                indexed_title = _clean_derived_title(name_by_id.get(m_id.group(1), ""))
            first_user = ""
            # 若前 128KB 未找到首条用户消息或模型（大系统提示/skills 场景），扩大扫描至 2MB
            scan_lines = head_lines
            if st.st_size > 128 * 1024 and not any('"turn_context"' in ln or '"user_message"' in ln for ln in head_lines):
                try:
                    with path.open("rb") as f2:
                        scan_lines = f2.read(2 * 1024 * 1024).decode("utf-8", errors="replace").splitlines()
                except OSError:
                    pass
            for line in scan_lines + tail_lines:
                if not line.startswith("{"):
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                rtype = rec.get("type")
                payload = rec.get("payload")
                if not isinstance(payload, dict):
                    continue
                if rtype == "turn_context" or (rtype == "event_msg" and payload.get("type") == "thread_settings_applied"):
                    cfg = _codex_settings(payload)
                    model, effort, speed = cfg.get("model", model), cfg.get("effort", effort), cfg.get("speed", speed)
                    if rtype != "turn_context":
                        continue
                    ap = payload.get("approval_policy")
                    sp = payload.get("sandbox_policy")
                    reviewer = payload.get("approval_reviewer")
                    # Codex 新版落盘把沙箱类型写在 sandbox_policy.type（旧版为 mode）；必须优先读取 type 避免把 danger-full-access 误判为沙箱内
                    sp_val = (sp.get("type") or sp.get("mode")) if isinstance(sp, dict) else (sp if isinstance(sp, str) else "")
                    sp_low = str(sp_val or "").strip().lower()
                    ap_low = ap.strip().lower() if isinstance(ap, str) and ap.strip() else ""
                    if sp_low in {"read-only", "read_only"}:
                        permission = "plan"
                    elif ap_low == "never" and sp_low in {"danger-full-access", "danger_full_access"}:
                        permission = "bypass"
                    elif ap_low == "never" and sp_low in {"workspace-write", "workspace_write"}:
                        permission = "never"
                    elif ap_low == "never":
                        # 沙箱类型未知或缺失时保守按按需审批处理，绝不推断为 bypass 避免重启时关闭沙箱
                        permission = "on_request"
                    elif reviewer or ap_low in {"auto-review", "auto_review", "approve-for-me"}:
                        permission = "auto_review"
                    elif ap_low:
                        permission = normalize_permission_mode("codex", ap_low, strict=False)
                elif rtype == "event_msg" and payload.get("type") == "user_message" and not first_user:
                    msg = payload.get("message")
                    if isinstance(msg, str):
                        first_user = _clean_derived_title(msg)
                elif rtype == "response_item" and payload.get("type") == "message" and payload.get("role") == "user" and not first_user:
                    parts = payload.get("content")
                    if isinstance(parts, list):
                        raw_text = " ".join(
                            str(p.get("text") or "")
                            for p in parts
                            if isinstance(p, dict) and p.get("type") in {"input_text", "text"}
                        )
                        if not raw_text.lstrip().startswith(_CODEX_SYS_PREFIXES):
                            first_user = _clean_derived_title(raw_text)
            title = indexed_title or first_user
        elif a == "agy":
            first_user = ""
            for line in head_lines + tail_lines:
                if not line.startswith("{"):
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                rtype = str(rec.get("type") or "")
                if rtype in {"user", "USER_INPUT"} and not first_user:
                    raw_text = str(rec.get("content") or rec.get("text") or "")
                    m = re.search(r"<USER_REQUEST>\s*(.*?)(?:</USER_REQUEST>|$)", raw_text, re.DOTALL)
                    candidate = m.group(1) if m else raw_text
                    first_user = _clean_derived_title(candidate)
                elif rtype == "SYSTEM_MESSAGE":
                    txt = str(rec.get("content") or "")
                    mm = _AGY_MODEL_CHANGE_RE.search(txt)
                    if mm:
                        model = mm.group(1).strip()
                elif rtype in {"model", "assistant", "response", "turn_end", "meta", "PLANNER_RESPONSE"}:
                    lbl = rec.get("modelLabel") or rec.get("model_label") or rec.get("model")
                    if isinstance(lbl, str) and lbl.strip():
                        model = lbl.strip()
            title = agy_native_title or first_user

    result = {k: v for k, v in (("title", title), ("model", model), ("effort", effort), ("speed", speed), ("permission", permission)) if v}
    if len(_SESSION_META_CACHE) > 2048:
        _SESSION_META_CACHE.clear()
    _SESSION_META_CACHE[key] = result
    return result


def _parse_frontmatter_desc(path: Path) -> tuple[str, str]:
    """轻量读取 SKILL.md / prompt.md 的 frontmatter name 与 description。"""
    try:
        raw = path.read_text(encoding="utf-8", errors="replace")[:4096]
    except OSError:
        return "", ""
    name = ""
    desc = ""
    if raw.startswith("---"):
        end = raw.find("\n---", 3)
        block = raw[3:end] if end > 0 else raw[3:1024]
        for ln in block.splitlines():
            s = ln.strip()
            if s.startswith("name:"):
                name = s[5:].strip().strip("\"'")
            elif s.startswith("description:"):
                desc = s[12:].strip().strip("\"'")
        if not desc and end > 0:
            body = raw[end + 4 :].strip().splitlines()
            desc = next((b.strip().lstrip("# ") for b in body if b.strip()), "")
    else:
        body = raw.strip().splitlines()
        desc = next((b.strip().lstrip("# ") for b in body if b.strip()), "")
    return name, desc[:180]


def _walk_skill_dirs(roots: list[Path], source: str) -> list[dict[str, str]]:
    found: list[dict[str, str]] = []
    seen: set[str] = set()
    for root in roots:
        if not root.is_dir():
            continue
        try:
            children = sorted(root.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            continue
        for child in children:
            skill_md = child / "SKILL.md" if child.is_dir() else (child if child.suffix.lower() == ".md" else None)
            if not skill_md or not skill_md.is_file():
                continue
            fm_name, desc = _parse_frontmatter_desc(skill_md)
            token = (fm_name or (child.name if child.is_dir() else child.stem)).strip()
            if not token or token in seen:
                continue
            seen.add(token)
            found.append({
                "name": token,
                "description": desc or f"{source} skill",
                "source": source,
            })
    return found


def discover_commands(agent: str, cwd: str = "", kind: str = "slash") -> list[dict[str, str]]:
    """发现各 Harness 的 `$skill` 与 `/` 命令目录（含 Codex `$skill`、Claude `/` 与 Agy `/workflow` + `$skill`）。"""
    ag = agent.strip().lower()
    k = kind.strip().lower()
    home = Path.home()
    codex_home = Path(os.environ.get("CODEX_HOME") or (home / ".codex"))
    cwd_path = Path(cwd).expanduser().resolve() if cwd else None

    # 向上溯源至 git 根目录的 .codex/skills、.agents/skills、.claude/skills
    project_roots: list[Path] = []
    if cwd_path and cwd_path.is_dir():
        cur = cwd_path
        for _ in range(5):
            project_roots.append(cur)
            if (cur / ".git").exists() or cur == cur.parent:
                break
            cur = cur.parent

    if k in {"mentions", "all"}:
        # Codex `$skill` 与 Agy `$skill` 补全
        skill_dirs: list[Path] = []
        for pr in project_roots:
            skill_dirs.extend([pr / ".codex" / "skills", pr / ".agents" / "skills"])
        skill_dirs.extend([
            codex_home / "skills",
            codex_home / "skills" / ".system",
            home / ".agents" / "skills",
        ])
        if ag == "agy":
            skill_dirs.append(home / ".gemini" / "antigravity" / "builtin" / "skills")
        mentions = [{**item, "sigil": "$"} for item in _walk_skill_dirs(skill_dirs, "skill")]
        if k == "mentions":
            return mentions
    else:
        mentions = []

    # Slash commands
    cmds: list[dict[str, str]] = []
    seen: set[str] = set()

    def add_cmd(name: str, desc: str, source: str) -> None:
        if not name or name in seen:
            return
        seen.add(name)
        cmds.append({"name": name, "sigil": "/", "description": desc, "source": source})

    if ag == "codex":
        for name, desc in (
            ("compact", "压缩当前上下文并保留核心摘要"),
            ("review", "审阅当前工作区变更或 PR Diff"),
            ("model", "切换当前会话模型与推理强度"),
            ("diff", "查看当前未提交的 Git 改动"),
            ("status", "显示当前会话状态、上下文用量与配置"),
        ):
            add_cmd(name, desc, "builtin")
        prompts_dir = codex_home / "prompts"
        if prompts_dir.is_dir():
            for md in sorted(prompts_dir.glob("*.md"), key=lambda p: p.name.lower()):
                _, desc = _parse_frontmatter_desc(md)
                add_cmd(f"prompts:{md.stem}", desc or "Codex 自定义 Prompt", "prompt")
    elif ag == "agy":
        # 超越 Alma：直接支持 Agy 内置斜杠工作流 + 本地技能！
        for name, desc in (
            ("goal", "设定长期目标并持续自主推进直到完成"),
            ("plan", "复杂任务先做分步规划与方案对齐"),
            ("compact", "压缩当前对话上下文释放窗口"),
            ("grill-me", "通过深度反问压力测试当前设计方案"),
            ("boost", "开启深度思考、多视角规划与严格核验"),
            ("learn", "把本次纠偏或配置沉淀为长期规则"),
            ("browser", "通过内置浏览器执行网页交互任务"),
        ):
            add_cmd(name, desc, "workflow")
        wf_dirs = [*(pr / ".agents" / "workflows" for pr in project_roots), home / ".agents" / "workflows"]
        for wdir in wf_dirs:
            if not wdir.is_dir():
                continue
            for md in sorted(wdir.glob("*.md"), key=lambda p: p.name.lower()):
                _, desc = _parse_frontmatter_desc(md)
                add_cmd(md.stem, desc or "工作流", "workflow")
        skill_dirs = [*(pr / ".agents" / "skills" for pr in project_roots), home / ".agents" / "skills"]
        for sk in _walk_skill_dirs(skill_dirs, "skill"):
            add_cmd(sk["name"], sk["description"], "skill")
    elif ag == "claude":
        for name, desc in (
            ("compact", "压缩对话历史并保留摘要"),
            ("clear", "清空当前会话上下文"),
            ("context", "查看当前上下文占用分布"),
            ("cost", "查看本会话耗时与费用"),
            ("review", "代码审查"),
            ("init", "生成项目 CLAUDE.md 说明"),
        ):
            add_cmd(name, desc, "builtin")
        cmd_dirs = [*(pr / ".claude" / "commands" for pr in project_roots), home / ".claude" / "commands"]
        for cdir in cmd_dirs:
            if not cdir.is_dir():
                continue
            for md in sorted(cdir.rglob("*.md")):
                rel = md.relative_to(cdir).with_suffix("")
                cname = ":".join(rel.parts)
                _, desc = _parse_frontmatter_desc(md)
                add_cmd(cname, desc or "Claude 命令", "command")
        skill_dirs = [*(pr / ".claude" / "skills" for pr in project_roots), home / ".claude" / "skills", home / ".agents" / "skills"]
        for sk in _walk_skill_dirs(skill_dirs, "skill"):
            add_cmd(sk["name"], sk["description"], "skill")
    else:
        add_cmd("compact", "压缩当前对话上下文", "builtin")
    return mentions + cmds


def compute_diff_stats(diff_text: str) -> tuple[int, int]:
    """统计 unified diff 的增删行数。"""
    added = 0
    removed = 0
    for ln in diff_text.splitlines():
        if ln.startswith("+") and not ln.startswith("+++"):
            added += 1
        elif ln.startswith("-") and not ln.startswith("---"):
            removed += 1
    return added, removed


_VISUAL_MARKER_RE = re.compile(r"\[akashic-visual:([0-9a-f]{16})\]")
_DESIGN_MARKER_RE = re.compile(r"\[akashic-design:([^\]\s]+):([0-9a-f]{16}):(canvas|preview)\]")


def _is_akashic_visual_tool(name: str) -> bool:
    low = name.strip().lower()
    return low == "render_visual" or low.endswith(": render_visual") or low.endswith("__render_visual")


def _is_akashic_design_tool(name: str) -> bool:
    low = name.strip().lower()
    return (
        low.startswith("design_")
        or ": design_" in low
        or "__design_" in low
    )


def _extract_mcp_is_error(raw_out: Any) -> bool:
    if isinstance(raw_out, dict):
        return bool(raw_out.get("isError") or raw_out.get("is_error"))
    if isinstance(raw_out, str):
        s = raw_out.strip()
        if s.startswith("{") and ("isError" in s or "is_error" in s):
            try:
                parsed = json.loads(s)
                if isinstance(parsed, dict):
                    return bool(parsed.get("isError") or parsed.get("is_error"))
            except json.JSONDecodeError:
                pass
    return False


def _attach_visual_design_markers(tool: dict[str, Any], raw_result: str) -> None:
    """在截断前仅从可信 render_visual / design_* 工具的成功输出提取渲染凭据，防止长输出丢图或普通命令误触发。"""
    if not raw_result or tool.get("is_error"):
        return
    tname = str(tool.get("name") or "")
    inp = tool.get("input") if isinstance(tool.get("input"), dict) else {}
    if _is_akashic_visual_tool(tname) and not tool.get("visual"):
        vm = _VISUAL_MARKER_RE.search(raw_result)
        if vm:
            vid = vm.group(1)
            vtitle = str(inp.get("title") or "").strip()
            if not vtitle:
                tm = re.search(r"^###\s+(.+)$", raw_result, re.MULTILINE)
                if tm:
                    vtitle = tm.group(1).strip()
            vsummary = str(inp.get("summary") or "").strip()
            tool["visual"] = {"id": vid, "title": vtitle or "交互图", "summary": vsummary}
    if _is_akashic_design_tool(tname) and not tool.get("design"):
        dm = _DESIGN_MARKER_RE.search(raw_result)
        if dm:
            tool["design"] = {
                "session": dm.group(1),
                "document_id": dm.group(2),
                "view": dm.group(3),
            }


def enrich_items_for_ui(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """为解析出的 ChatItem 补充 changed_files 统计、Subagent 任务卡与 Akashic Visuals/Design 渲染元信息。"""
    for item in items:
        tool = item.get("tool")
        if not isinstance(tool, dict):
            continue
        tname = str(tool.get("name") or "")
        low = tname.lower()
        inp = tool.get("input") if isinstance(tool.get("input"), dict) else {}
        diff = str(tool.get("diff") or "")
        if diff and not tool.get("diff_stats"):
            a, r = compute_diff_stats(diff)
            files = []
            for ln in diff.splitlines():
                if ln.startswith("+++ b/"):
                    files.append(ln[6:].strip())
            tool["diff_stats"] = {"added": a, "removed": r, "files": files}
        result_text = str(tool.get("result") or "")
        if tool.get("done") and not tool.get("is_error") and result_text:
            _attach_visual_design_markers(tool, result_text)
        # 识别 Subagent / 委派任务调用，供 Akashic 原生 ToolTaskSummary 渲染
        if low in {"agent", "task", "invoke_subagent", "subagent", "spawn_agent"} and not tool.get("task_summary"):
            role = str(inp.get("Role") or inp.get("subagent_type") or inp.get("role") or inp.get("description") or tname).strip()
            prompt = str(inp.get("Prompt") or inp.get("prompt") or inp.get("description") or "").strip()
            model = str(inp.get("Model") or inp.get("model") or "").strip()
            tags = [x for x in (str(inp.get("TypeName") or inp.get("subagent_type") or "").strip(),) if x]
            preview = str(tool.get("result") or "").strip().splitlines()[0][:120] if tool.get("done") and tool.get("result") else (prompt[:120] if prompt else "正在执行子任务…")
            tool["task_summary"] = {
                "kind": "task",
                "title": role or "子代理任务",
                "tags": tags,
                "detail": model,
                "preview": preview,
                "state": {
                    "label": "失败" if tool.get("is_error") else ("完成" if tool.get("done") else "运行中"),
                    "tone": "error" if tool.get("is_error") else ("done" if tool.get("done") else "live"),
                },
            }
    return items


def search_transcript_snippet(path: Path, query: str, max_bytes: int = 512 * 1024) -> str:
    """在本地 transcript 尾窗检索关键词，返回命中上下文短片段。"""
    q = query.strip()
    if not q or not path.is_file():
        return ""
    try:
        size = path.stat().st_size
        with path.open("rb") as fh:
            if size > max_bytes:
                fh.seek(size - max_bytes)
            text = fh.read(max_bytes).decode("utf-8", errors="ignore")
    except OSError:
        return ""
    idx = text.lower().rfind(q.lower())
    if idx < 0:
        return ""
    lo = max(0, idx - 32)
    hi = min(len(text), idx + len(q) + 64)
    snippet = text[lo:hi]
    snippet = re.sub(r'\\n|\\t|[\r\n\t]+', " ", snippet)
    snippet = re.sub(r'["{}\[\]]+', " ", snippet)
    snippet = re.sub(r"\s+", " ", snippet).strip()
    return ("…" if lo > 0 else "") + snippet[:110] + ("…" if hi < len(text) else "")

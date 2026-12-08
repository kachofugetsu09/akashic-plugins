"""各 Harness 启动参数、本地 Transcript 定位与增量 GUI IR 解析（codex / agy / claude）。"""
from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path
from typing import Any

_SESSION_ID_RE = re.compile(r"^[0-9a-fA-F-]{6,80}$")
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_USER_REQ_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.DOTALL)
_AGY_TS_HEADER_RE = re.compile(r"^(?:Created At:[^\n]*\n)?(?:Completed At:[^\n]*\n)?")
_CODEX_SYS_PREFIXES = (
    "# AGENTS.md instructions",
    "<environment_context>",
    "<permissions instructions>",
    "<INSTRUCTIONS>",
    "<collaboration_mode>",
)

HARNESS_CATALOG: tuple[dict[str, Any], ...] = (
    {
        "id": "codex",
        "label": "Codex",
        "short": "OpenAI CLI",
        "supports_worktree": True,
        "efforts": ["low", "medium", "high"],
        "models": [
            {"id": "gpt-6-luna", "label": "gpt-6-luna", "note": "轻量敏捷"},
            {"id": "gpt-6.2-sol", "label": "gpt-6.2-sol", "note": "主力编码"},
            {"id": "gpt-6.2-astra", "label": "gpt-6.2-astra", "note": "深度评审"},
        ],
    },
    {
        "id": "agy",
        "label": "Antigravity",
        "short": "Google agy CLI",
        "supports_worktree": True,
        "efforts": [],
        "models": [
            {"id": "gemini-4-hydrogen-medium", "label": "gemini-4-hydrogen-medium", "note": "Hydrogen · 中"},
            {"id": "gemini-4-hydrogen-high", "label": "gemini-4-hydrogen-high", "note": "Hydrogen · 高"},
            {"id": "gemini-4-neon-high", "label": "gemini-4-neon-high", "note": "Neon · 高"},
        ],
    },
    {
        "id": "claude",
        "label": "Claude Code",
        "short": "Anthropic CLI",
        "supports_worktree": True,
        "efforts": [],
        "models": [
            {"id": "sonnet", "label": "sonnet", "note": "日常均衡"},
            {"id": "opus", "label": "opus", "note": "复杂重构"},
        ],
    },
    {
        "id": "opencode",
        "label": "OpenCode",
        "short": "Multi-provider CLI",
        "supports_worktree": True,
        "efforts": [],
        "models": [{"id": "", "label": "默认模型", "note": "跟随配置"}],
    },
)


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


def summarize_tool(name: str, args: dict[str, Any]) -> str | None:
    def pick(*keys: str) -> str:
        for k in keys:
            v = args.get(k)
            if isinstance(v, str) and v.strip():
                return v.strip()
        return ""

    low = name.lower()
    if low in {"bash", "shell", "exec_command", "run_command", "container.exec"}:
        summary = pick("description", "toolSummary", "CommandLine", "command", "cmd")
    elif low in {"read", "read_file", "edit", "edit_file", "write", "write_file"}:
        summary = pick("Path", "file_path", "path", "target")
    elif low in {"grep", "glob", "search", "search_web"}:
        summary = pick("pattern", "query", "Query")
    else:
        summary = pick("description", "toolSummary", "title", "command", "CommandLine", "Path", "path", "query", "url")
    if not summary:
        return None
    compact = " ".join(summary.split())
    return clip_text(compact, 140)


def build_launch_args(kind: str, model: str = "", effort: str = "", permission: str = "ask") -> list[str]:
    """按 Harness 原生 CLI 语义构造透传在 `herdr agent start ... --` 之后的参数。"""
    args: list[str] = []
    k = kind.strip().lower()
    m = model.strip()
    eff = effort.strip().lower()
    perm = permission.strip().lower()

    if k == "codex":
        if m:
            args.extend(["-m", m])
        if eff in {"low", "medium", "high", "xhigh"}:
            args.extend(["-c", f'model_reasoning_effort="{eff}"'])
        if perm == "auto":
            args.extend(["-a", "never"])
        elif perm == "plan":
            args.extend(["-s", "read-only"])
        else:
            args.extend(["-a", "on-request"])
    elif k == "agy":
        if m:
            args.extend(["--model", m])
        if eff in {"low", "medium", "high", "xhigh", "max"}:
            args.extend(["--effort", eff])
        if perm == "auto":
            args.append("--dangerously-skip-permissions")
        elif perm == "plan":
            args.extend(["--mode", "plan"])
    elif k == "claude":
        if m:
            args.extend(["--model", m])
        if perm == "auto":
            args.append("--dangerously-skip-permissions")
        elif perm == "plan":
            args.extend(["--permission-mode", "plan"])
    elif m:
        args.extend(["--model", m])
    return args


def locate_local_transcript(agent: str, kind: str, value: str, cwd: str = "") -> Path | None:
    """将 pane.agent_session 映射到本机落盘 Transcript 文件。"""
    if kind == "path" and value:
        p = Path(value).expanduser()
        return p if p.is_file() else None
    home = Path.home()
    a = agent.lower()
    if a == "agy":
        conv_id = value.strip() if value and _SESSION_ID_RE.match(value) else ""
        if not conv_id and cwd:
            cache_file = home / ".gemini" / "antigravity-cli" / "cache" / "last_conversations.json"
            if cache_file.is_file():
                try:
                    mapping = json.loads(cache_file.read_text(encoding="utf-8"))
                    if isinstance(mapping, dict):
                        resolved = str(Path(cwd).expanduser().resolve())
                        raw_id = mapping.get(cwd) or mapping.get(resolved) or ""
                        if isinstance(raw_id, str) and _SESSION_ID_RE.match(raw_id):
                            conv_id = raw_id
                except (OSError, json.JSONDecodeError):
                    pass
        if not conv_id:
            return None
        for root_name in ("antigravity-cli", "antigravity"):
            cand = home / ".gemini" / root_name / "brain" / conv_id.lower() / ".system_generated" / "logs" / "transcript.jsonl"
            if cand.is_file():
                return cand
        return None
    if not value or not _SESSION_ID_RE.match(value):
        return None
    if a == "codex":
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


_ATTACH_IMG_RE = re.compile(r"^\s*附件图片路径:\s*(.+?)\s*$", re.MULTILINE)


def _merge_attached_images(text: str, existing: list[str]) -> list[str]:
    seen = list(existing)
    for m in _ATTACH_IMG_RE.finditer(text):
        p = m.group(1).strip()
        if p and p not in seen:
            seen.append(p)
    return seen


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
        args = raw_args
    elif payload.get("input") is not None:
        args = {"input": payload.get("input")}
    elif isinstance(payload.get("action"), dict):
        args = dict(payload["action"])
    else:
        args = {}
    if raw_name in {"shell", "container.exec", "exec_command"} or payload.get("type") == "local_shell_call":
        cmd = args.get("cmd") or args.get("command")
        if isinstance(cmd, list):
            cmd = " ".join(str(x) for x in cmd)
        return "Bash", {"command": cmd or "", **({"workdir": args["workdir"]} if args.get("workdir") else {})}
    return raw_name, args


def parse_codex_chunk(raw: bytes, pending_tools: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    emitted: set[str] = set()
    for line in raw.splitlines():
        if not line.strip():
            continue
        if b'"response_item"' not in line and b'"turn_aborted"' not in line and b'"compacted"' not in line:
            continue
        try:
            obj = json.loads(line.decode("utf-8", errors="replace"))
        except json.JSONDecodeError:
            continue
        rec_type = obj.get("type")
        payload = obj.get("payload")
        if not isinstance(payload, dict):
            continue
        ts = obj.get("timestamp")
        item_id = str(payload.get("id") or _hash_id("codex", line))
        if rec_type == "compacted":
            items.append({"id": item_id, "kind": "notice", "time": ts, "text": "上下文已压缩"})
            continue
        if rec_type == "event_msg":
            if payload.get("type") == "turn_aborted":
                items.append({"id": item_id, "kind": "notice", "time": ts, "text": "本轮已中断"})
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
                if any(body.lstrip().startswith(pref) for pref in _CODEX_SYS_PREFIXES):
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
            elif body:
                items.append({"id": item_id, "kind": "assistant", "time": ts, "text": body})
        elif ptype == "reasoning":
            raw_summary = payload.get("summary")
            summary: list[Any] = raw_summary if isinstance(raw_summary, list) else []
            text = "\n\n".join(str(s.get("text") or "") for s in summary if isinstance(s, dict)).strip()
            if text:
                items.append({"id": item_id, "kind": "thinking", "time": ts, "text": clip_text(text, 8000)})
        elif ptype in {"function_call", "custom_tool_call", "local_shell_call"}:
            call_id = str(payload.get("call_id") or item_id)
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
            pending_tools[call_id] = tool_item
            emitted.add(item_id)
            items.append(tool_item)
        elif ptype in {"function_call_output", "custom_tool_call_output"}:
            call_id = str(payload.get("call_id") or "")
            tool_item = pending_tools.get(call_id)
            if not tool_item:
                continue
            out = payload.get("output")
            text = out if isinstance(out, str) else json.dumps(out, ensure_ascii=False)
            text = _ANSI_RE.sub("", text)
            tool_item["tool"]["result"] = clip_text(text, 6000) if text.strip() else None
            tool_item["tool"]["is_error"] = bool(payload.get("is_error"))
            tool_item["tool"]["done"] = True
            if tool_item["id"] not in emitted:
                emitted.add(tool_item["id"])
                items.append(tool_item)
    return items


def _load_agy_full_map(transcript_path: Path | None) -> dict[int, dict[str, Any]]:
    if not transcript_path:
        return {}
    full_file = transcript_path.with_name("transcript_full.jsonl")
    if not full_file.is_file():
        return {}
    by_step: dict[int, dict[str, Any]] = {}
    try:
        for line in full_file.read_bytes().splitlines():
            if not line.strip():
                continue
            obj = json.loads(line.decode("utf-8", errors="replace"))
            if isinstance(obj, dict) and isinstance(obj.get("step_index"), int):
                by_step[obj["step_index"]] = obj
    except (OSError, json.JSONDecodeError):
        pass
    return by_step


def parse_agy_chunk(
    raw: bytes,
    pending_tools: dict[str, dict[str, Any]],
    transcript_path: Path | None = None,
) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    fifo: list[dict[str, Any]] = [
        t for t in pending_tools.values() if t.get("tool") and not t["tool"].get("done")
    ]
    full_map: dict[int, dict[str, Any]] | None = None
    emitted: set[str] = set()

    for line in raw.splitlines():
        if not line.strip():
            continue
        try:
            rec = json.loads(line.decode("utf-8", errors="replace"))
        except json.JSONDecodeError:
            continue
        if not isinstance(rec, dict) or not isinstance(rec.get("step_index"), int):
            continue
        if rec.get("truncated_fields"):
            if full_map is None:
                full_map = _load_agy_full_map(transcript_path)
            rec = full_map.get(rec["step_index"], rec)

        step = rec["step_index"]
        mid = f"agy:{step}"
        ts = rec.get("created_at")
        rtype = rec.get("type")

        if rtype == "USER_INPUT":
            raw_content = str(rec.get("content") or "")
            m = _USER_REQ_RE.search(raw_content)
            text = (m.group(1) if m else raw_content).strip()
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
                tname = str(call.get("name") or "tool")
                raw_targs = call.get("args")
                targs: dict[str, Any] = raw_targs if isinstance(raw_targs, dict) else {}
                tid = f"{mid}:{idx}"
                tool_item = {
                    "id": tid,
                    "kind": "tool",
                    "time": ts,
                    "tool": {
                        "id": tid,
                        "name": tname,
                        "summary": summarize_tool(tname, targs),
                        "input": clean_input_obj(targs),
                        "done": False,
                    },
                }
                fifo.append(tool_item)
                pending_tools[tid] = tool_item
                emitted.add(tid)
                items.append(tool_item)
        elif rtype == "GENERIC":
            if not fifo:
                continue
            tool_item = fifo.pop(0)
            raw_res = str(rec.get("content") or rec.get("error") or "")
            cleaned = _AGY_TS_HEADER_RE.sub("", _ANSI_RE.sub("", raw_res)).strip()
            tool_item["tool"]["result"] = clip_text(cleaned, 6000) if cleaned else None
            tool_item["tool"]["is_error"] = rec.get("status") == "ERROR"
            tool_item["tool"]["done"] = True
            if tool_item["id"] not in emitted:
                emitted.add(tool_item["id"])
                items.append(tool_item)
        elif rtype == "ERROR_MESSAGE":
            err = str(rec.get("error") or "").strip()
            if err:
                items.append({"id": mid, "kind": "notice", "time": ts, "text": clip_text(err, 2000)})
        elif rtype == "CHECKPOINT":
            items.append({"id": mid, "kind": "notice", "time": ts, "text": "上下文已压缩"})
    return items


def parse_claude_chunk(raw: bytes, pending_tools: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    emitted: set[str] = set()
    for line in raw.splitlines():
        if not line.strip() or b'"message"' not in line:
            continue
        try:
            rec = json.loads(line.decode("utf-8", errors="replace"))
        except json.JSONDecodeError:
            continue
        if rec.get("isMeta") or rec.get("isSidechain"):
            continue
        rtype = rec.get("type")
        if rec.get("isCompactSummary"):
            items.append({"id": str(rec.get("uuid") or _hash_id("cl", line)), "kind": "notice", "time": rec.get("timestamp"), "text": "上下文已压缩"})
            continue
        if rtype not in {"user", "assistant"}:
            continue
        content = (rec.get("message") or {}).get("content")
        parts = [{"type": "text", "text": content}] if isinstance(content, str) else (content if isinstance(content, list) else [])
        uid = str(rec.get("uuid") or _hash_id("cl", line))
        ts = rec.get("timestamp")
        for idx, p in enumerate(parts):
            if not isinstance(p, dict):
                continue
            pid = f"{uid}:{idx}" if idx else uid
            ptype = p.get("type")
            if rtype == "assistant" and ptype == "text":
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
                tool_item = {
                    "id": pid,
                    "kind": "tool",
                    "time": ts,
                    "tool": {"id": tid, "name": tname, "summary": summarize_tool(tname, targs), "input": clean_input_obj(targs), "done": False},
                }
                pending_tools[tid] = tool_item
                emitted.add(pid)
                items.append(tool_item)
            elif ptype == "tool_result":
                tid = str(p.get("tool_use_id") or "")
                tool_item = pending_tools.get(tid)
                if not tool_item:
                    continue
                rc: Any = p.get("content")
                if isinstance(rc, str):
                    text = rc
                elif isinstance(rc, list):
                    text = "\n".join(str(x.get("text") or "") for x in rc if isinstance(x, dict))
                else:
                    text = ""
                tool_item["tool"]["result"] = clip_text(_ANSI_RE.sub("", text).strip(), 6000) or None
                tool_item["tool"]["is_error"] = bool(p.get("is_error"))
                tool_item["tool"]["done"] = True
                if tool_item["id"] not in emitted:
                    emitted.add(tool_item["id"])
                    items.append(tool_item)
            elif rtype == "user" and ptype == "text":
                text = str(p.get("text") or "").strip()
                images = _merge_attached_images(text, [])
                if text or images:
                    row: dict[str, Any] = {"id": pid, "kind": "user", "time": ts, "text": text}
                    if images:
                        row["images"] = images
                    items.append(row)
    return items


def parse_transcript_chunk(
    agent: str,
    raw: bytes,
    pending_tools: dict[str, dict[str, Any]],
    transcript_path: Path | None = None,
) -> list[dict[str, Any]]:
    a = agent.lower()
    if a == "codex":
        return parse_codex_chunk(raw, pending_tools)
    if a == "agy":
        return parse_agy_chunk(raw, pending_tools, transcript_path)
    if a == "claude":
        return parse_claude_chunk(raw, pending_tools)
    return []

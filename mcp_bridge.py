"""Herdr 跨机器 MCP 桥接：为本机与 SSH 远端的 Codex / Agy 暴露 Akashic visualize 与 design 工具，并安全同步受管 Skill。"""
from __future__ import annotations

import asyncio
import json
import os
import stat
import tempfile
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

MANAGED_SKILL_MARKER = "<!-- akashic-herdr-managed-skill -->"
BRIDGE_DIR_REL = ".cache/akashic-herdr"
BRIDGE_SOCK_NAME = "bridge.sock"
MCP_SCRIPT_NAME = "mcp-server.py"
MAX_SOCKET_LINE_BYTES = 16 * 1024 * 1024


def herdr_design_session_id(machine_id: str, pane_id: str) -> str:
    """将 Herdr 机器与窗格映射为稳定的 Design 会话标识，前后端共用同一公式。"""
    mid = (machine_id or "local").strip() or "local"
    pid = (pane_id or "default").strip() or "default"
    return f"herdr:{mid}:{pid}"


def default_bridge_dir(home: Path | None = None) -> Path:
    return (home or Path.home()) / BRIDGE_DIR_REL


def default_bridge_socket(home: Path | None = None) -> Path:
    return default_bridge_dir(home) / BRIDGE_SOCK_NAME


def default_mcp_script(home: Path | None = None) -> Path:
    return default_bridge_dir(home) / MCP_SCRIPT_NAME


# 零第三方依赖的单文件 stdio MCP 服务，部署到本机与 SSH 远端 ~/.cache/akashic-herdr/mcp-server.py。
# 通过同机 Unix Socket（bridge.sock）经 Herdr 双向通道回到 Akashic 主进程执行 visuals / design。
MCP_SERVER_SCRIPT = r'''#!/usr/bin/env python3
"""Akashic Herdr stdio MCP server (zero third-party dependencies)."""
from __future__ import annotations

import base64
import json
import mimetypes
import os
import re
import socket
import sys
import time
from pathlib import Path
from urllib.parse import unquote

MAX_HTML_BYTES = 8 * 1024 * 1024
MAX_INLINE_TOTAL = 8 * 1024 * 1024
DEFAULT_SOCK = Path(os.environ.get("AKASHIC_HERDR_BRIDGE_SOCK") or (Path.home() / ".cache" / "akashic-herdr" / "bridge.sock"))


def _pane_id() -> str:
    return (
        os.environ.get("HERDR_PANE_ID")
        or os.environ.get("HC_TERMINAL_ID")
        or os.environ.get("AKASHIC_HERDR_PANE_ID")
        or ""
    ).strip()


def _bridge_call(op: str, params: dict, timeout: float = 120.0) -> dict:
    sock_path = Path(os.environ.get("AKASHIC_HERDR_BRIDGE_SOCK") or str(DEFAULT_SOCK))
    payload = (json.dumps({"op": op, "params": params}, ensure_ascii=False) + "\n").encode("utf-8")
    deadline = time.monotonic() + 3.0
    last_err: Exception | None = None
    while True:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(timeout)
        try:
            s.connect(str(sock_path))
            s.sendall(payload)
            s.shutdown(socket.SHUT_WR)
            chunks = bytearray()
            while True:
                part = s.recv(65536)
                if not part:
                    break
                chunks.extend(part)
                if b"\n" in part:
                    break
            line = bytes(chunks).split(b"\n", 1)[0]
            if not line:
                raise RuntimeError("bridge returned empty response")
            msg = json.loads(line.decode("utf-8", errors="replace"))
            if not isinstance(msg, dict):
                raise RuntimeError("bridge returned invalid response")
            if msg.get("error"):
                err = msg["error"]
                if isinstance(err, dict):
                    raise RuntimeError(str(err.get("message") or err.get("code") or "bridge error"))
                raise RuntimeError(str(err))
            return dict(msg.get("result") or {})
        except (FileNotFoundError, ConnectionRefusedError) as exc:
            last_err = exc
            if time.monotonic() >= deadline:
                raise RuntimeError(f"Akashic Herdr 桥接未就绪 ({sock_path}): {exc}") from exc
            time.sleep(0.15)
        finally:
            try:
                s.close()
            except OSError:
                pass


def _extract_html_title(html: str, fallback: str) -> str:
    m = re.search(r"<title[^>]*>(.*?)</title>", html, re.IGNORECASE | re.DOTALL)
    if m:
        cleaned = re.sub(r"\s+", " ", m.group(1)).strip()
        if cleaned:
            return cleaned[:80]
    return fallback[:80]


def _inline_local_html(entry: Path) -> tuple[str, list[str], list[str]]:
    if entry.stat().st_size > MAX_HTML_BYTES:
        raise ValueError(f"HTML 文件超过 {MAX_HTML_BYTES // 1024 // 1024} MB 限制")
    with entry.open("rb") as fh:
        raw = fh.read(MAX_HTML_BYTES + 1)
    if len(raw) > MAX_HTML_BYTES:
        raise ValueError(f"HTML 文件超过 {MAX_HTML_BYTES // 1024 // 1024} MB 限制")
    text = raw.decode("utf-8", errors="replace")
    base_dir = entry.parent.resolve()
    total = len(raw)
    inlined: list[str] = []
    missing: list[str] = []

    def _read_bounded(target: Path, budget: int) -> bytes | None:
        if budget <= 0:
            return None
        try:
            if target.stat().st_size > budget:
                return None
            with target.open("rb") as fh:
                data = fh.read(budget + 1)
            return data if len(data) <= budget else None
        except OSError:
            return None

    def _resolve_local(ref: str) -> Path | None:
        cleaned = unquote(ref.split("#", 1)[0].split("?", 1)[0]).strip()
        if not cleaned or re.match(r"^(?:https?:|data:|blob:|mailto:|javascript:|//)", cleaned, re.I):
            return None
        cand = (base_dir / cleaned).resolve()
        if not cand.is_relative_to(base_dir):
            return None
        return cand

    def _repl_css(match: re.Match[str]) -> str:
        nonlocal total
        href = match.group(1)
        target = _resolve_local(href)
        if target is None:
            return match.group(0)
        if not target.is_file():
            missing.append(href)
            return match.group(0)
        data = _read_bounded(target, MAX_INLINE_TOTAL - total)
        if data is None:
            return match.group(0)
        total += len(data)
        inlined.append(href)
        return f"<style>{data.decode('utf-8', errors='replace')}</style>"

    def _repl_js(match: re.Match[str]) -> str:
        nonlocal total
        src = match.group(1)
        target = _resolve_local(src)
        if target is None:
            return match.group(0)
        if not target.is_file():
            missing.append(src)
            return match.group(0)
        data = _read_bounded(target, MAX_INLINE_TOTAL - total)
        if data is None:
            return match.group(0)
        total += len(data)
        inlined.append(src)
        body = data.decode("utf-8", errors="replace").replace("</script", "<\\/script")
        return f"<script>{body}</script>"

    def _repl_img(match: re.Match[str]) -> str:
        nonlocal total
        prefix, src, suffix = match.group(1), match.group(2), match.group(3)
        target = _resolve_local(src)
        if target is None:
            return match.group(0)
        if not target.is_file():
            missing.append(src)
            return match.group(0)
        data = _read_bounded(target, MAX_INLINE_TOTAL - total)
        if data is None:
            return match.group(0)
        total += len(data)
        inlined.append(src)
        mime = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
        uri = f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"
        return f"{prefix}{uri}{suffix}"

    text = re.sub(
        r"""<link\b[^>]*rel=["']stylesheet["'][^>]*href=["']([^"']+)["'][^>]*>""",
        _repl_css,
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(
        r"""<script\b[^>]*src=["']([^"']+)["'][^>]*>\s*</script>""",
        _repl_js,
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(
        r"""(<img\b[^>]*src=["'])([^"']+)(["'])""",
        _repl_img,
        text,
        flags=re.IGNORECASE,
    )
    return text, inlined, missing


def _prepare_show_html_args(args: dict, cwd: str) -> dict:
    out = dict(args)
    raw_path = str(out.get("path") or "").strip()
    if not raw_path:
        raise ValueError("path 不能为空")
    base = Path(cwd or os.getcwd()).resolve()
    target = Path(raw_path).expanduser()
    resolved = (target if target.is_absolute() else (base / target)).resolve()
    if not resolved.is_relative_to(base):
        raise ValueError(f"只能发布当前工作目录（{base}）内的 HTML 文件：{resolved}")
    if not resolved.is_file():
        raise ValueError(f"HTML 文件不存在：{resolved}")
    if resolved.suffix.lower() not in {".html", ".htm"}:
        raise ValueError(f"入口需要是 .html 文件：{resolved.name}")
    html, inlined, missing = _inline_local_html(resolved)
    rel = str(resolved.relative_to(base))
    title = str(out.get("title") or "").strip() or _extract_html_title(html, resolved.stem)
    out["_html_content"] = html
    out["_source_path"] = rel
    out["_resolved_title"] = title
    out["_inlined"] = inlined
    out["_missing"] = missing
    return out


class _Transport:
    """自动兼容 NDJSON 与 Content-Length 帧格式的标准 MCP stdio 传输层。"""

    def __init__(self) -> None:
        self.framed = False

    def read_message(self) -> dict | None:
        buf = sys.stdin.buffer
        while True:
            line = buf.readline()
            if not line:
                return None
            stripped = line.strip()
            if not stripped:
                continue
            if stripped.startswith(b"{"):
                self.framed = False
                return json.loads(stripped.decode("utf-8", errors="replace"))
            # Content-Length header framing
            self.framed = True
            headers: dict[str, str] = {}
            cur = line
            while cur and cur.strip():
                if b":" in cur:
                    k, v = cur.split(b":", 1)
                    headers[k.decode("ascii", errors="ignore").strip().lower()] = v.decode("ascii", errors="ignore").strip()
                cur = buf.readline()
            length = int(headers.get("content-length", "0"))
            if length <= 0:
                continue
            body = buf.read(length)
            if not body:
                return None
            return json.loads(body.decode("utf-8", errors="replace"))

    def write_message(self, payload: dict) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        out = sys.stdout.buffer
        if self.framed:
            out.write(f"Content-Length: {len(raw)}\r\n\r\n".encode("ascii") + raw)
        else:
            out.write(raw + b"\n")
        out.flush()


def _handle_rpc(req: dict) -> dict | None:
    method = str(req.get("method") or "")
    rid = req.get("id")
    params = req.get("params") if isinstance(req.get("params"), dict) else {}

    # Notifications have no id and expect no reply.
    if rid is None and method.startswith("notifications/"):
        return None

    def ok(result: dict) -> dict:
        return {"jsonrpc": "2.0", "id": rid, "result": result}

    def err(code: int, message: str) -> dict:
        return {"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": message}}

    if method == "initialize":
        proto = str(params.get("protocolVersion") or "2024-11-05")
        return ok(
            {
                "protocolVersion": proto,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "akashic-herdr", "version": "1.0.0"},
            }
        )
    if method == "ping":
        return ok({})
    if method == "tools/list":
        try:
            res = _bridge_call(
                "mcp_list",
                {"pane_id": _pane_id(), "cwd": os.getcwd()},
                timeout=15.0,
            )
            return ok({"tools": res.get("tools") or []})
        except Exception as exc:
            return err(-32603, str(exc))
    if method == "tools/call":
        name = str(params.get("name") or "").strip()
        arguments = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
        if not name:
            return err(-32602, "missing tool name")
        cwd = os.getcwd()
        try:
            call_args = _prepare_show_html_args(arguments, cwd) if name == "design_show_html" else arguments
            res = _bridge_call(
                "mcp_call",
                {
                    "name": name,
                    "arguments": call_args,
                    "pane_id": _pane_id(),
                    "cwd": cwd,
                },
                timeout=125.0,
            )
            return ok(res)
        except Exception as exc:
            return ok({"content": [{"type": "text", "text": str(exc)}], "isError": True})
    if rid is None:
        return None
    return err(-32601, f"Method not found: {method}")


def _cli_main(argv: list[str]) -> int:
    # 便捷 CLI 兜底：python3 mcp-server.py --send-visual <file.html> --title "..." [--summary "..."]
    path = ""
    title = ""
    summary = ""
    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok == "--send-visual" and i + 1 < len(argv):
            path = argv[i + 1]
            i += 2
        elif tok == "--title" and i + 1 < len(argv):
            title = argv[i + 1]
            i += 2
        elif tok == "--summary" and i + 1 < len(argv):
            summary = argv[i + 1]
            i += 2
        else:
            i += 1
    if not path:
        sys.stderr.write("Usage: mcp-server.py --send-visual <path.html> --title <title> [--summary <summary>]\n")
        return 2
    target = Path(path).expanduser().resolve()
    html = target.read_text(encoding="utf-8", errors="replace")
    res = _bridge_call(
        "mcp_call",
        {
            "name": "render_visual",
            "arguments": {
                "title": title or _extract_html_title(html, target.stem),
                "summary": summary or title or target.stem,
                "html": html,
                "draft": False,
            },
            "pane_id": _pane_id(),
            "cwd": os.getcwd(),
        },
        timeout=125.0,
    )
    for item in res.get("content") or []:
        if isinstance(item, dict) and item.get("type") == "text":
            sys.stdout.write(str(item.get("text") or "") + "\n")
    return 1 if res.get("isError") else 0


def main() -> int:
    if len(sys.argv) > 1 and sys.argv[1].startswith("--"):
        return _cli_main(sys.argv[1:])
    transport = _Transport()
    while True:
        try:
            req = transport.read_message()
        except Exception:
            break
        if req is None:
            break
        if not isinstance(req, dict):
            continue
        reply = _handle_rpc(req)
        if reply is not None:
            transport.write_message(reply)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
'''


DESIGN_SKILL_MD = f"""---
name: akashic-design
description: 在 Akashic Herdr 右侧“设计”工作台里用 open-pencil 画界面原型、海报、架构图或发布 HTML 网页预览，用户可在右侧画布实时查看与协同编辑。用户要求做原型图、界面设计、UI 稿、画布设计或展示网页原型时使用。
---
{MANAGED_SKILL_MARKER}

# Akashic Design（右侧「设计」工作台）

当前会话通过 `akashic` MCP 接入了 Akashic 原生「设计」工作台（`open-pencil`）：

1. **画矢量界面 / 原型稿**：
   - 先调用 `design_document`（`action: "list"` / `"create"` / `"open"`）确定本会话的设计文档；
   - 再调用 `design_render` 用 JSX 绘制界面结构，用 `design_update_node` / `design_get_jsx` / `design_describe` 迭代调整；
   - 每次修改会自动保存新修订并实时推到用户右侧「设计」标签页，用户与你可以共同编辑同一份 `.fig` 文档。
2. **发布工作区 HTML 原型到右侧「设计」预览**：
   - 直接调用 `design_show_html`（传 `path` 指向当前工作区内的 `.html` 文件，支持本地和 SSH 远端）；
   - 需要转成可编辑图层时传 `import_layers: true`；
   - 无需为了展示页面去起临时 HTTP 服务或截图。
"""


def build_managed_skills(visuals_skill_dir: Path | None = None) -> dict[str, str]:
    """构造同步到本机与远端 Agent 的受管 Skill 文件映射（相对 skills 根目录）。"""
    files: dict[str, str] = {
        "akashic-design/SKILL.md": DESIGN_SKILL_MD,
    }
    if visuals_skill_dir and visuals_skill_dir.is_dir():
        skill_md = visuals_skill_dir / "SKILL.md"
        if skill_md.is_file():
            raw = skill_md.read_text(encoding="utf-8")
            # 替换 Akashic 主对话的 load_tools 说明为 Herdr MCP 直接调用说明，其余写法原样保留。
            adapted = raw.replace(
                "name: visualize\n",
                "name: akashic-visualize\n",
                1,
            )
            adapted = adapted.replace(
                "`render_visual` 把一段 HTML 渲染成回复里的交互图。它不在常驻工具里：先用 `load_tools` 传入插件工具目录中\nvisuals 的准确 ID（形如 `visuals@release`）取得 schema，再用 `tool_call` 传入 `name: \"render_visual\"` 和参数调用。",
                f"{MANAGED_SKILL_MARKER}\n\n`render_visual` 把一段 HTML 渲染成当前 Herdr 会话里的原生交互图（通过 `akashic` MCP 直接调用 `render_visual`，无需 `load_tools`）。交互按钮可调用 `window.sendPrompt(\"...\")` 将追问直接发回当前会话。",
            )
            if MANAGED_SKILL_MARKER not in adapted:
                adapted = f"{MANAGED_SKILL_MARKER}\n{adapted}"
            files["akashic-visualize/SKILL.md"] = adapted
        for extra in ("charts.md", "diagrams.md", "interactive.md"):
            src = visuals_skill_dir / extra
            if src.is_file():
                files[f"akashic-visualize/{extra}"] = src.read_text(encoding="utf-8")
    else:
        files["akashic-visualize/SKILL.md"] = f"""---
name: akashic-visualize
description: 在当前 Akashic Herdr 会话中调用 MCP render_visual 直接渲染交互式图表、架构图、流程图与参数模拟，支持 window.ak 与纸张主题 token。
---
{MANAGED_SKILL_MARKER}

# Akashic Visualize（会话内原生渲染）

调用 `akashic` MCP 提供的 `render_visual` 工具，提交 `title`、`summary` 与自包含 HTML body 片段（可使用内联 `<style>`、`<script>`、SVG、Canvas 以及内联的 `window.ak` 图表工具包）。
- 可先传 `draft: true` 获取 720px 预检截图自查，再省略 `draft` 正式发布到会话流中。
- 图表中的交互按钮可调用 `window.sendPrompt("...")` 向当前会话发送下一条消息。
"""
    return files


def _atomic_write_text(target: Path, content: str, *, mode: int | None = None) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
        if mode is not None:
            os.chmod(tmp_path, mode)
        elif target.is_file():
            try:
                os.chmod(tmp_path, stat.S_IMODE(target.stat().st_mode))
            except OSError:
                pass
        tmp_path.replace(target)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def sync_local_agent_assets(
    skills: dict[str, str],
    *,
    register_mcp: bool = True,
    home: Path | None = None,
) -> dict[str, Any]:
    """在目标主机落盘 mcp-server.py、同步受管 Skill，并安全幂等登记 Agy MCP（Codex 走会话级 -c，不改写用户 config.toml）。"""
    base_home = (home or Path.home()).resolve()
    bridge_dir = base_home / BRIDGE_DIR_REL
    bridge_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(bridge_dir, 0o700)

    script_path = bridge_dir / MCP_SCRIPT_NAME
    existing_script = script_path.read_text(encoding="utf-8") if script_path.is_file() else ""
    if existing_script != MCP_SERVER_SCRIPT:
        _atomic_write_text(script_path, MCP_SERVER_SCRIPT, mode=0o755)
    else:
        os.chmod(script_path, 0o755)

    # 按技能顶层目录分组：若目录已有用户自定义 SKILL.md（不含受管标记），保护整个目录（含参考文档）不覆写。
    grouped_skills: dict[str, dict[str, str]] = {}
    for rel, content in skills.items():
        top = rel.split("/", 1)[0]
        grouped_skills.setdefault(top, {})[rel] = content

    skill_roots = [base_home / ".agents" / "skills"]
    codex_dir = base_home / ".codex"
    if codex_dir.is_dir():
        skill_roots.append(codex_dir / "skills")
    written_skills: list[str] = []
    for root in skill_roots:
        for top, entries in grouped_skills.items():
            skill_md = root / top / "SKILL.md"
            if skill_md.is_file():
                try:
                    cur_md = skill_md.read_text(encoding="utf-8")
                except OSError:
                    continue
                if MANAGED_SKILL_MARKER not in cur_md:
                    continue
            for rel, content in entries.items():
                target = root / rel
                if target.is_file():
                    try:
                        if target.read_text(encoding="utf-8") == content:
                            continue
                    except OSError:
                        continue
                _atomic_write_text(target, content)
                written_skills.append(str(target))

    registered: list[str] = []
    if register_mcp:
        # 仅在 ~/.gemini 存在时幂等登记 Agy MCP；读取或解析失败时直接中止，绝不覆盖用户配置；用户主动 disabled 时不重新启用。
        gemini_dir = base_home / ".gemini"
        if gemini_dir.is_dir():
            agy_cfg = gemini_dir / "config" / "mcp_config.json"
            data: dict[str, Any] | None = {}
            if agy_cfg.is_file():
                try:
                    parsed = json.loads(agy_cfg.read_text(encoding="utf-8"))
                    data = parsed if isinstance(parsed, dict) else None
                except (OSError, json.JSONDecodeError):
                    data = None
            if data is not None:
                raw_servers = data.get("mcpServers")
                if raw_servers is None:
                    servers: dict[str, Any] = {}
                    data["mcpServers"] = servers
                elif isinstance(raw_servers, dict):
                    servers = raw_servers
                else:
                    servers = {}
                    data = None
                if data is not None:
                    desired = {
                        "command": "python3",
                        "args": [str(script_path)],
                        "disabled": False,
                    }
                    cur_entry = servers.get("akashic")
                    is_our_entry = (
                        isinstance(cur_entry, dict)
                        and cur_entry.get("command") == "python3"
                        and cur_entry.get("args") == [str(script_path)]
                    )
                    is_old_managed = (
                        isinstance(cur_entry, dict)
                        and cur_entry.get("command") == "python3"
                        and isinstance(cur_entry.get("args"), list)
                        and len(cur_entry["args"]) == 1
                        and str(cur_entry["args"][0]).endswith(f"/{BRIDGE_DIR_REL}/{MCP_SCRIPT_NAME}")
                    )
                    should_write = cur_entry is None or (
                        is_old_managed and not is_our_entry and cur_entry.get("disabled") is not True
                    )
                    if should_write:
                        servers["akashic"] = desired
                        _atomic_write_text(agy_cfg, json.dumps(data, ensure_ascii=False, indent=2) + "\n")
                        registered.append(f"agy:{agy_cfg}")

    return {
        "script_path": str(script_path),
        "socket_path": str(bridge_dir / BRIDGE_SOCK_NAME),
        "written_skills": written_skills,
        "registered": registered,
    }


McpRpcHandler = Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]]


class LocalMcpSocketServer:
    """本机非容器模式下的 Unix Socket 服务，承接 mcp-server.py 的请求并转发给 HerdrService。"""

    def __init__(self, handler: McpRpcHandler, *, socket_path: Path | None = None) -> None:
        self._handler = handler
        self.socket_path = socket_path or default_bridge_socket()
        self._server: asyncio.AbstractServer | None = None
        self._sem = asyncio.Semaphore(16)

    async def start(self) -> None:
        if self._server is not None:
            return
        self.socket_path.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(self.socket_path.parent, 0o700)
        if self.socket_path.exists() or self.socket_path.is_symlink():
            st = os.lstat(self.socket_path)
            if not stat.S_ISSOCK(st.st_mode):
                raise RuntimeError(f"拒绝移除非 socket 路径: {self.socket_path}")
            self.socket_path.unlink(missing_ok=True)
        self._server = await asyncio.start_unix_server(
            self._serve_client,
            path=str(self.socket_path),
            limit=MAX_SOCKET_LINE_BYTES,
        )
        os.chmod(self.socket_path, 0o600)

    async def close(self) -> None:
        server = self._server
        self._server = None
        if server is not None:
            server.close()
            await server.wait_closed()
        self.socket_path.unlink(missing_ok=True)

    async def _serve_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if self._sem.locked():
            try:
                writer.write(b'{"error":{"code":"busy","message":"MCP bridge busy"}}\n')
                await writer.drain()
            except Exception:
                pass
            finally:
                writer.close()
            return
        async with self._sem:
            try:
                raw = await asyncio.wait_for(reader.readline(), timeout=15.0)
                if not raw:
                    return
                req = json.loads(raw.decode("utf-8", errors="replace"))
                op = str(req.get("op") or "")
                params = req.get("params") if isinstance(req.get("params"), dict) else {}
                try:
                    result = await self._handler(op, params)
                    reply: dict[str, Any] = {"result": result}
                except Exception as exc:
                    reply = {"error": {"code": "error", "message": str(exc)}}
                writer.write((json.dumps(reply, ensure_ascii=False) + "\n").encode("utf-8"))
                await writer.drain()
            except Exception:
                pass
            finally:
                try:
                    writer.close()
                    await writer.wait_closed()
                except Exception:
                    pass

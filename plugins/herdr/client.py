"""本机 Herdr Unix Socket 异步客户端与本地文件操作。"""
from __future__ import annotations

import asyncio
import json
import os
import secrets
import shutil
import stat
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from .foreground import foreground_profile
from .model_catalog import PROBE_SOURCE, read_probe_output
from .protocol import (
    MAX_LINE_BYTES,
    HerdrError,
    HerdrTimeoutError,
    HerdrUnavailableError,
    MachineConfig,
    build_event_subscriptions,
    extract_snapshot_pane_ids,
    extract_snapshot_topology_ids,
    is_topology_resubscribe_candidate,
    resolve_local_socket,
)
from .workspace_ops import (
    browse_workspace_local,
    git_diff_local,
    git_status_local,
    read_workspace_binary_local,
    read_workspace_file_local,
)

EventCallback = Callable[[dict[str, Any]], Awaitable[None]]


def _detect_git_branch(directory: Path) -> tuple[bool, str]:
    """零子进程快速识别目录是否为 Git 仓库并读取当前分支名。"""
    git_entry = directory / ".git"
    if not git_entry.exists():
        return False, ""
    head_file = git_entry / "HEAD" if git_entry.is_dir() else None
    if git_entry.is_file():
        try:
            first = git_entry.read_text(encoding="utf-8", errors="ignore").strip()
            if first.startswith("gitdir:"):
                gd = Path(first[len("gitdir:") :].strip())
                if not gd.is_absolute():
                    gd = (directory / gd).resolve()
                head_file = gd / "HEAD"
        except OSError:
            return True, ""
    if not head_file or not head_file.is_file():
        return True, ""
    try:
        ref = head_file.read_text(encoding="utf-8", errors="ignore").strip()
    except OSError:
        return True, ""
    if ref.startswith("ref: refs/heads/"):
        return True, ref[len("ref: refs/heads/") :]
    return True, ref[:8] if ref else "HEAD"


def _safe_filename(raw: str) -> str:
    base = Path(raw).name.strip().replace("\x00", "")
    if not base or base in {".", ".."}:
        return "attachment"
    return base[:160]


def _read_window(target: Path, offset: int, size: int, *, line: bool = False) -> bytes:
    with target.open("rb") as fh:
        fh.seek(offset)
        return fh.readline(size) if line else fh.read(size)


class LocalHerdrClient:
    """直连本机 Herdr Unix socket，提供 NDJSON RPC、事件订阅与本地磁盘增量读。"""

    def __init__(self, machine: MachineConfig) -> None:
        self.machine = machine
        self._seq = 0

    def _next_id(self) -> str:
        self._seq += 1
        return f"ak-{self._seq}"

    def socket_path(self) -> Path:
        return resolve_local_socket(self.machine.session, self.machine.socket_path)

    async def call(self, method: str, params: dict[str, Any] | None = None, timeout: float = 10.0) -> dict[str, Any]:
        sock = self.socket_path()
        if not sock.exists():
            raise HerdrUnavailableError(f"herdr socket 不存在: {sock}")
        try:
            reader, writer = await asyncio.wait_for(asyncio.open_unix_connection(str(sock), limit=MAX_LINE_BYTES), timeout=timeout)
        except TimeoutError as exc:
            raise HerdrTimeoutError(f"连接 herdr socket 超时: {method}") from exc
        except OSError as exc:
            raise HerdrUnavailableError(f"无法连接 herdr socket ({sock}): {exc}") from exc
        try:
            payload = json.dumps({"id": self._next_id(), "method": method, "params": params or {}}, ensure_ascii=False)
            writer.write((payload + "\n").encode("utf-8"))
            await asyncio.wait_for(writer.drain(), timeout=timeout)
            raw = await asyncio.wait_for(reader.readline(), timeout=timeout)
        except TimeoutError as exc:
            raise HerdrTimeoutError(f"herdr {method} 超时") from exc
        except OSError as exc:
            raise HerdrUnavailableError(f"herdr 连接中断 ({method}): {exc}") from exc
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass
        if not raw:
            raise HerdrUnavailableError(f"herdr 关闭了连接 ({method})")
        msg = json.loads(raw.decode("utf-8", errors="replace"))
        if msg.get("error"):
            err = msg["error"]
            raise HerdrError(str(err.get("code") or "error"), str(err.get("message") or "herdr error"))
        return dict(msg.get("result") or {})

    async def model_catalog(self, kind: str) -> dict[str, object]:
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-c", PROBE_SOURCE + "\nimport sys; print(json.dumps(probe_catalog(sys.argv[1])))", kind,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            raw, _ = await asyncio.wait_for(proc.communicate(), timeout=22)
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
        return read_probe_output(raw)

    async def foreground_profile(self, pane_id: str, agent: str) -> dict[str, str]:
        reply = await self.call("pane.process_info", {"pane_id": pane_id}, timeout=4.0)
        return await asyncio.to_thread(foreground_profile, agent, reply["process_info"])

    async def snapshot(self) -> dict[str, Any]:
        res = await self.call("session.snapshot", {}, timeout=6.0)
        snap = res.get("snapshot")
        if not isinstance(snap, dict):
            raise HerdrUnavailableError("herdr 返回空快照")
        return snap

    async def ensure_server(self) -> None:
        if self.socket_path().exists():
            try:
                await self.call("ping", {}, timeout=2.0)
                return
            except HerdrError:
                pass
        binary = self.machine.herdr_bin or shutil.which("herdr") or str(Path.home() / ".local" / "bin" / "herdr")
        if not Path(binary).exists():
            raise HerdrUnavailableError("本机未找到 herdr 可执行文件")
        cmd = [binary]
        if self.machine.session and self.machine.session != "default":
            cmd.extend(["--session", self.machine.session])
        cmd.append("server")
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            start_new_session=True,
        )
        for _ in range(40):
            await asyncio.sleep(0.15)
            if self.socket_path().exists():
                try:
                    await self.call("ping", {}, timeout=1.5)
                    return
                except HerdrError:
                    pass
            if proc.returncode is not None:
                break
        raise HerdrUnavailableError("启动本机 herdr server 失败")

    async def subscribe(self, on_event: EventCallback, stop: asyncio.Event) -> None:
        sock = self.socket_path()
        if not sock.exists():
            raise HerdrUnavailableError(f"herdr socket 不存在: {sock}")
        include_panes = True
        while not stop.is_set():
            pane_ids: list[str] = []
            subscribed_panes: set[str] = set()
            subscribed_ws: set[str] = set()
            subscribed_tabs: set[str] = set()
            if include_panes:
                try:
                    raw_snap = await self.snapshot()
                    pane_ids = extract_snapshot_pane_ids(raw_snap)
                    subscribed_panes, subscribed_ws, subscribed_tabs = extract_snapshot_topology_ids(raw_snap)
                except HerdrUnavailableError:
                    raise
                except HerdrError:
                    include_panes = False
            reader, writer = await asyncio.open_unix_connection(str(sock), limit=MAX_LINE_BYTES)
            resubscribe = False
            try:
                subs = build_event_subscriptions(pane_ids if include_panes else ())
                req = json.dumps({"id": self._next_id(), "method": "events.subscribe", "params": {"subscriptions": subs}})
                writer.write((req + "\n").encode("utf-8"))
                await writer.drain()
                ack_raw = await asyncio.wait_for(reader.readline(), timeout=5.0)
                if not ack_raw:
                    raise HerdrUnavailableError("herdr 订阅握手失败")
                ack = json.loads(ack_raw.decode("utf-8", errors="replace"))
                if ack.get("error"):
                    err = ack["error"]
                    code = str(err.get("code") or "subscribe_failed")
                    if include_panes and pane_ids and code in {"pane_not_found", "invalid_request"}:
                        include_panes = False
                        continue
                    raise HerdrError(code, str(err.get("message") or "subscribe failed"))
                retry = None if include_panes else asyncio.get_running_loop().time() + 5
                include_panes = True
                while not stop.is_set():
                    read_task = asyncio.create_task(reader.readline())
                    stop_task = asyncio.create_task(stop.wait())
                    try:
                        timeout = None if retry is None else max(0, retry - asyncio.get_running_loop().time())
                        done, _ = await asyncio.wait({read_task, stop_task}, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
                    finally:
                        read_task.cancel()
                        stop_task.cancel()
                    if not done or (retry is not None and asyncio.get_running_loop().time() >= retry):
                        resubscribe = True
                        break
                    if stop_task in done:
                        break
                    line = read_task.result()
                    if not line:
                        raise HerdrUnavailableError("herdr 事件流已关闭")
                    try:
                        event = json.loads(line.decode("utf-8", errors="replace"))
                    except json.JSONDecodeError:
                        continue
                    if isinstance(event, dict) and isinstance(event.get("event"), str):
                        await on_event(event)
                        if is_topology_resubscribe_candidate(event, subscribed_panes, subscribed_ws, subscribed_tabs):
                            try:
                                next_snap = await self.snapshot()
                            except HerdrUnavailableError:
                                raise
                            except HerdrError:
                                resubscribe = True
                                break
                            next_panes, next_ws, next_tabs = extract_snapshot_topology_ids(next_snap)
                            if next_panes != subscribed_panes:
                                resubscribe = True
                                break
                            subscribed_ws = next_ws
                            subscribed_tabs = next_tabs
            finally:
                writer.close()
                try:
                    await writer.wait_closed()
                except OSError:
                    pass
            if not resubscribe:
                break

    async def file_mtime(self, path: str) -> int | None:
        try:
            info = Path(path).stat()
        except FileNotFoundError:
            return None
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("需要普通文件")
        return info.st_mtime_ns // 1_000_000

    async def read_file_slice(self, path: str, offset: int = 0, limit: int = 512 * 1024) -> dict[str, Any]:
        target = Path(path)
        if not target.is_file():
            return {"exists": False, "size": 0, "offset": 0, "data": b""}
        stat = target.stat()
        size = stat.st_size
        start = min(max(0, offset), size)
        read_len = max(0, min(limit, size - start))
        chunk = _read_window(target, start, read_len)
        # 仅提交完整 NDJSON 行，防止切在半行或 UTF-8 多字节字符中间导致丢消息。
        last_nl = chunk.rfind(b"\n")
        if last_nl >= 0:
            chunk = chunk[: last_nl + 1]
        elif start + len(chunk) < size and len(chunk) >= limit:
            # 单行本身超过分页上限时跳至下一换行符，避免游标永久卡死。
            extra = _read_window(target, start + len(chunk), 4 * 1024 * 1024, line=True)
            chunk = chunk + extra
        else:
            chunk = b""
        return {"exists": True, "size": size, "offset": start + len(chunk), "data": chunk}

    async def read_file_tail(self, path: str, before_offset: int = -1, max_bytes: int = 512 * 1024) -> dict[str, Any]:
        """参考 Alma ET.readBefore：从 EOF 或 before_offset 向前按行边界反向读取尾窗。"""
        target = Path(path)
        if not target.is_file():
            return {"exists": False, "size": 0, "start_offset": 0, "end_offset": 0, "has_older": False, "data": b""}
        size = target.stat().st_size
        if size == 0:
            return {"exists": True, "size": 0, "start_offset": 0, "end_offset": 0, "has_older": False, "data": b""}
        end = size if before_offset < 0 or before_offset > size else before_offset
        if end == 0:
            return {"exists": True, "size": size, "start_offset": 0, "end_offset": 0, "has_older": False, "data": b""}
        read_start = max(0, end - max(16 * 1024, max_bytes))
        raw = _read_window(target, read_start, end - read_start)
        # 尾部对齐到最后一个完整换行符（避免写入中的半行 JSONL）
        if before_offset < 0:
            last_nl = raw.rfind(b"\n")
            if last_nl >= 0:
                end = read_start + last_nl + 1
                raw = raw[: last_nl + 1]
            else:
                return {"exists": True, "size": size, "start_offset": 0, "end_offset": 0, "has_older": False, "data": b""}
        # 头部若不在字节 0，跳过首个截断残行
        start = read_start
        if start > 0:
            first_nl = raw.find(b"\n")
            if first_nl >= 0:
                start = read_start + first_nl + 1
                raw = raw[first_nl + 1 :]
            else:
                # 单行超出当前窗口：回退让调用方倍增 max_bytes
                return {"exists": True, "size": size, "start_offset": end, "end_offset": end, "has_older": True, "data": b""}
        return {
            "exists": True,
            "size": size,
            "start_offset": start,
            "end_offset": end,
            "has_older": start > 0,
            "data": raw,
        }

    async def list_dirs(self, base_path: str = "") -> dict[str, Any]:
        root = Path(base_path or "~").expanduser().resolve()
        if not root.is_dir():
            raise HerdrError("not_found", f"目录不存在: {root}")
        is_git, branch = _detect_git_branch(root)
        entries = []
        for child in sorted(root.iterdir(), key=lambda p: p.name.lower()):
            if child.name.startswith("."):
                continue
            try:
                if not child.is_dir():
                    continue
                c_git, c_branch = _detect_git_branch(child)
            except OSError:
                continue
            entries.append({
                "name": child.name,
                "path": str(child),
                "is_git_repo": c_git,
                "git_branch": c_branch,
            })
        return {
            "path": str(root),
            "home": str(Path.home().resolve()),
            "is_git_repo": is_git,
            "git_branch": branch,
            "entries": entries,
        }

    async def list_files(self, cwd: str, query: str = "", limit: int = 50) -> list[dict[str, str]]:
        """轻量扫描工作区相对文件路径，供 Composer `@file` 补全使用。"""
        root = Path(cwd or "~").expanduser().resolve()
        if not root.is_dir():
            return []
        needle = query.strip().lower()
        skip_dirs = {".git", "node_modules", "__pycache__", ".venv", "venv", "dist", "build", ".next", ".mypy_cache", ".pytest_cache", "target"}
        results: list[dict[str, str]] = []
        visited = 0
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = sorted(d for d in dirnames if d not in skip_dirs and not d.startswith("."))
            rel_dir = Path(dirpath).relative_to(root)
            for fname in sorted(filenames):
                if fname.startswith("."):
                    continue
                visited += 1
                if visited > 4000:
                    return results
                rel = str(rel_dir / fname) if str(rel_dir) != "." else fname
                if needle and needle not in rel.lower():
                    continue
                results.append({"path": rel, "name": fname})
                if len(results) >= limit:
                    return results
        return results

    async def mkdir(self, parent: str, name: str) -> dict[str, Any]:
        clean = Path(name.strip()).name
        if not clean or clean in {".", ".."} or "/" in name or "\\" in name:
            raise HerdrError("bad_request", "无效的目录名")
        target = Path(parent or "~").expanduser().resolve() / clean
        target.mkdir(parents=True, exist_ok=True)
        return {"path": str(target)}

    async def write_upload(self, upload_root: Path, filename: str, data: bytes) -> str:
        clean = _safe_filename(filename)
        upload_root.mkdir(parents=True, exist_ok=True)
        os.chmod(upload_root, 0o700)
        folder = upload_root / secrets.token_hex(6)
        folder.mkdir(mode=0o700, parents=True, exist_ok=False)
        dest = folder / clean
        dest.write_bytes(data)
        os.chmod(dest, 0o600)
        return str(dest)

    async def browse_workspace(self, cwd: str, rel_dir: str = "", *, show_hidden: bool = False) -> dict[str, Any]:
        return await browse_workspace_local(cwd, rel_dir, show_hidden=show_hidden)

    async def read_workspace_file(self, cwd: str, rel_path: str, *, max_bytes: int = 262_144, commit: str = "") -> dict[str, Any]:
        return await read_workspace_file_local(cwd, rel_path, max_bytes=max_bytes, commit=commit)

    async def read_workspace_binary(self, cwd: str, rel_path: str) -> tuple[bytes, str]:
        return await read_workspace_binary_local(cwd, rel_path)

    async def git_status(self, cwd: str, scope: str = "wt") -> dict[str, Any]:
        return await git_status_local(cwd, scope=scope)

    async def git_diff(self, cwd: str, path: str = "", commit: str = "", *, max_bytes: int = 262_144) -> dict[str, Any]:
        return await git_diff_local(cwd, path=path, commit=commit, max_bytes=max_bytes)

"""本机 Herdr Unix Socket 异步客户端与本地文件操作。"""
from __future__ import annotations

import asyncio
import json
import os
import secrets
import shutil
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from .model_catalog import PROBE_SOURCE, read_probe_output
from .protocol import (
    EVENT_KINDS,
    HerdrError,
    HerdrTimeoutError,
    HerdrUnavailableError,
    MAX_LINE_BYTES,
    MachineConfig,
    resolve_local_socket,
)

EventCallback = Callable[[dict[str, Any]], Awaitable[None]]


def _safe_filename(raw: str) -> str:
    base = Path(raw).name.strip().replace("\x00", "")
    if not base or base in {".", ".."}:
        return "attachment"
    return base[:160]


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
        except asyncio.TimeoutError as exc:
            raise HerdrTimeoutError(f"连接 herdr socket 超时: {method}") from exc
        except OSError as exc:
            raise HerdrUnavailableError(f"无法连接 herdr socket ({sock}): {exc}") from exc
        try:
            payload = json.dumps({"id": self._next_id(), "method": method, "params": params or {}}, ensure_ascii=False)
            writer.write((payload + "\n").encode("utf-8"))
            await asyncio.wait_for(writer.drain(), timeout=timeout)
            raw = await asyncio.wait_for(reader.readline(), timeout=timeout)
        except asyncio.TimeoutError as exc:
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
        if "error" in msg and msg["error"]:
            err = msg["error"]
            raise HerdrError(str(err.get("code") or "error"), str(err.get("message") or "herdr error"))
        return dict(msg.get("result") or {})

    async def model_catalog(self, kind: str) -> dict[str, object]:
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-c", PROBE_SOURCE + "\nimport sys; print(json.dumps(probe_catalog(sys.argv[1])))", kind,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            raw, _ = await asyncio.wait_for(proc.communicate(), timeout=12)
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
        return read_probe_output(raw)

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
        reader, writer = await asyncio.open_unix_connection(str(sock), limit=MAX_LINE_BYTES)
        try:
            subs = [{"type": kind} for kind in EVENT_KINDS]
            req = json.dumps({"id": self._next_id(), "method": "events.subscribe", "params": {"subscriptions": subs}})
            writer.write((req + "\n").encode("utf-8"))
            await writer.drain()
            ack_raw = await asyncio.wait_for(reader.readline(), timeout=5.0)
            if not ack_raw:
                raise HerdrUnavailableError("herdr 订阅握手失败")
            ack = json.loads(ack_raw.decode("utf-8", errors="replace"))
            if ack.get("error"):
                err = ack["error"]
                raise HerdrError(str(err.get("code") or "subscribe_failed"), str(err.get("message") or "subscribe failed"))
            while not stop.is_set():
                read_task = asyncio.create_task(reader.readline())
                stop_task = asyncio.create_task(stop.wait())
                done, pending = await asyncio.wait({read_task, stop_task}, return_when=asyncio.FIRST_COMPLETED)
                for task in pending:
                    task.cancel()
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
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass

    async def read_file_slice(self, path: str, offset: int = 0, limit: int = 512 * 1024) -> dict[str, Any]:
        target = Path(path)
        if not target.is_file():
            return {"exists": False, "size": 0, "offset": 0, "data": b""}
        stat = target.stat()
        size = stat.st_size
        start = min(max(0, offset), size)
        read_len = max(0, min(limit, size - start))
        with target.open("rb") as fh:
            fh.seek(start)
            chunk = fh.read(read_len)
        # 仅提交完整 NDJSON 行，防止切在半行或 UTF-8 多字节字符中间导致丢消息。
        last_nl = chunk.rfind(b"\n")
        if last_nl >= 0:
            chunk = chunk[: last_nl + 1]
        elif start + len(chunk) < size and len(chunk) >= limit:
            # 单行本身超过分页上限时跳至下一换行符，避免游标永久卡死。
            with target.open("rb") as fh:
                fh.seek(start + len(chunk))
                extra = fh.readline(4 * 1024 * 1024)
            chunk = chunk + extra
        else:
            chunk = b""
        return {"exists": True, "size": size, "offset": start + len(chunk), "data": chunk}

    async def list_dirs(self, base_path: str = "") -> dict[str, Any]:
        root = Path(base_path or "~").expanduser().resolve()
        if not root.is_dir():
            raise HerdrError("not_found", f"目录不存在: {root}")
        entries = []
        for child in sorted(root.iterdir(), key=lambda p: p.name.lower()):
            if child.name.startswith("."):
                continue
            if child.is_dir():
                entries.append({"name": child.name, "path": str(child)})
        return {"path": str(root), "home": str(Path.home()), "entries": entries[:200]}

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

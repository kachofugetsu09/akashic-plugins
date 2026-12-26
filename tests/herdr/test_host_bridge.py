"""验证 Herdr 在 host-bridge 模式下经 PROCESS_STREAMS 驱动本机与 SSH 轻桥及大帧分片写入。"""
from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from plugins.herdr.protocol import MachineConfig
from plugins.herdr.remote_bridge import MAX_STREAM_CHUNK, RemoteHerdrClient
from plugins.herdr.service import HerdrService


@dataclass(frozen=True)
class _FakeOutput:
    data: bytes
    next_offset: int
    eof: bool
    exit_code: int | None = None


class _FakeCtx:
    def __init__(self) -> None:
        self.scope_depth = 0

    @asynccontextmanager
    async def runtime_scope(self):
        self.scope_depth += 1
        try:
            yield
        finally:
            self.scope_depth -= 1

    async def spawn(self, coroutine: Any, *, name: str) -> asyncio.Task[Any]:
        async def run() -> Any:
            async with self.runtime_scope():
                return await coroutine

        return asyncio.create_task(run(), name=name)


class _FakeProcessStreams:
    def __init__(self) -> None:
        self.opened: list[dict[str, Any]] = []
        self.writes: list[bytes] = []
        self.closed: list[str] = []
        self._stdout_chunks: asyncio.Queue[bytes | None] = asyncio.Queue()
        self._stdout_offset = 0
        self._buf = bytearray()

    async def open(
        self,
        ctx: _FakeCtx,
        owner_key: str,
        *,
        argv: tuple[str, ...],
        cwd: str,
        env: dict[str, str],
    ) -> str:
        assert ctx.scope_depth > 0
        self.opened.append({"owner_key": owner_key, "argv": argv, "cwd": cwd, "env": env})
        await self._stdout_chunks.put(b'{"kind":"hello","home":"/home/hostuser"}\n')
        return "stream-1"

    async def read(
        self,
        ctx: _FakeCtx,
        owner_key: str,
        *,
        identity: str,
        stream: str,
        offset: int,
    ) -> _FakeOutput:
        assert ctx.scope_depth > 0
        if stream == "stderr":
            return _FakeOutput(b"", offset, True, 0)
        chunk = await self._stdout_chunks.get()
        if chunk is None:
            return _FakeOutput(b"", offset, True, 0)
        self._stdout_offset = offset + len(chunk)
        return _FakeOutput(chunk, self._stdout_offset, False, None)

    async def write(self, ctx: _FakeCtx, owner_key: str, *, identity: str, data: bytes) -> None:
        assert ctx.scope_depth > 0
        assert len(data) <= MAX_STREAM_CHUNK
        self.writes.append(data)
        self._buf.extend(data)
        while b"\n" in self._buf:
            line, _, tail = self._buf.partition(b"\n")
            self._buf = bytearray(tail)
            req = json.loads(line.decode("utf-8"))
            reply = json.dumps({"kind": "res", "id": req["id"], "result": {"ok": True, "op": req["op"]}}) + "\n"
            await self._stdout_chunks.put(reply.encode("utf-8"))

    async def close(self, ctx: _FakeCtx, owner_key: str, *, identity: str) -> bool:
        assert ctx.scope_depth > 0
        self.closed.append(identity)
        await self._stdout_chunks.put(None)
        return True


@pytest.mark.asyncio
async def test_remote_client_uses_process_streams_and_chunks_large_payloads() -> None:
    ctx = _FakeCtx()
    streams = _FakeProcessStreams()
    machine = MachineConfig(id="local", label="本机", transport="local")
    client = RemoteHerdrClient(machine, host_streams=(ctx, streams), local_on_host=True)
    try:
        big_text = "x" * (MAX_STREAM_CHUNK + 128_000)
        res = await client._request("echo", {"blob": big_text}, timeout=5.0)
        assert res["ok"] is True
        assert streams.opened[0]["argv"][0] == "python3"
        assert streams.opened[0]["cwd"] == "/"
        assert len(streams.writes) >= 2
        assert all(len(w) <= MAX_STREAM_CHUNK for w in streams.writes)
        assert client.remote_home == "/home/hostuser"
    finally:
        await client.close()
    assert "stream-1" in streams.closed


def test_service_switches_local_machine_to_host_bridge_stream(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AKASHIC_EXECUTION_MODE", "host-bridge")
    service = HerdrService(tmp_path)
    ctx = _FakeCtx()
    streams = _FakeProcessStreams()
    service.attach_process_streams(ctx, streams)
    client = service._client_for("local")
    assert isinstance(client, RemoteHerdrClient)
    assert client._local_on_host is True
    assert client._host_streams == (ctx, streams)


@pytest.mark.asyncio
async def test_fiber_drains_idle_bridge_readers_before_cleanup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from agent.plugin_composition import CompositionRoot, Context
    from agent.plugin_composition.context import drain_deadline
    from plugins.host_execution.contract import PROCESS_STREAMS

    class IdleStreams(_FakeProcessStreams):
        def __init__(self) -> None:
            super().__init__()
            self.readers: set[str] = set()
            self.idle = asyncio.Event()

        async def open(self, ctx, owner_key, **kwargs):
            return "stream-1"

        async def read(self, ctx, owner_key, *, identity, stream, offset):
            self.readers.add(stream)
            if self.readers == {"stdout", "stderr"}:
                self.idle.set()
            await asyncio.Future()

        async def close(self, ctx, owner_key, *, identity):
            self.closed.append(identity)
            return True

    monkeypatch.setenv("AKASHIC_EXECUTION_MODE", "host-bridge")
    root = CompositionRoot("herdr-idle-bridge-shutdown")
    service = HerdrService(tmp_path)
    streams = IdleStreams()

    async def provide(ctx: Context) -> None:
        await ctx.provide(PROCESS_STREAMS, streams)

    async def attach(ctx: Context) -> None:
        service.attach_process_streams(ctx, ctx.require(PROCESS_STREAMS))
        await ctx.effect(lambda: service.detach_process_streams, label="herdr-host-streams-cleanup")

    await root.mount(provide, name="host-execution")
    fiber = await root.mount(attach, name="herdr-host-streams", inject=(PROCESS_STREAMS,))
    client = service._client_for("local")
    assert isinstance(client, RemoteHerdrClient)
    try:
        await client._ensure_bridge()
        await asyncio.wait_for(streams.idle.wait(), timeout=2)
        deadline = drain_deadline.set(asyncio.get_running_loop().time() + 0.4)
        try:
            await fiber.dispose()
        finally:
            drain_deadline.reset(deadline)
        assert streams.closed == ["stream-1"]
        assert client._reader_task is None and client._stderr_task is None
    finally:
        await client.close()
        await root.dispose()


@pytest.mark.parametrize("local", [True, False])
def test_remote_bridge_list_dirs_does_not_truncate_at_200(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, local: bool,
) -> None:
    import subprocess
    from plugins.herdr import remote_bridge

    for i in range(249):
        (tmp_path / f"dir_{i:03d}").mkdir()
    (tmp_path / "zzz_akasic_agent").mkdir()
    (tmp_path / ".hidden").mkdir()

    # 共享解析器后原始脚本已超过 Base64 单参数上限。用真实启动命令走完一次 RPC。
    source = remote_bridge.REMOTE_BRIDGE_SCRIPT + "\n# " + "large bridge" * 10000
    monkeypatch.setattr(remote_bridge, "REMOTE_BRIDGE_SCRIPT", source)
    client = RemoteHerdrClient(MachineConfig("sample", "sample", ssh_target="example"), local_on_host=local)
    argv = client._build_argv()
    assert max(len(arg.encode()) for arg in argv) < 128 * 1024
    req = json.dumps({"id": "req-1", "op": "list_dirs", "params": {"path": str(tmp_path)}}) + "\n"
    proc = subprocess.run(
        argv if local else ("sh", "-c", argv[-1]),
        input=req,
        text=True,
        capture_output=True,
        timeout=10,
        check=True,
    )
    lines = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
    hello = next(item for item in lines if item.get("kind") == "hello")
    assert Path(hello["mcp_socket"]).is_relative_to(tmp_path)
    res = next(item for item in lines if item.get("kind") == "res" and item.get("id") == "req-1")
    names = [entry["name"] for entry in res["result"]["entries"]]
    assert len(names) == 250
    assert "zzz_akasic_agent" in names
    assert ".hidden" not in names


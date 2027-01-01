"""Exercise both Unix protocols; only the Docker daemon is simulated."""

import asyncio
import json
import os
from dataclasses import asdict
from unittest.mock import AsyncMock, Mock

import pytest

from plugins.host_execution.contract import WorkloadStartRejected, WorkloadStartRequest
from plugins.host_execution.controller import (
    WorkloadControllerServer,
    _lease_key,
    _request_lease,
    _stop_key,
)
from plugins.host_execution.controller_client import UnixWorkloadController

OLD, NEW = "a" * 64, "b" * 64


@pytest.fixture
def workload(tmp_path):
    for relative in ("plugin-data", "runtime/plugin-validation"):
        (tmp_path / relative).mkdir(parents=True)
    server = WorkloadControllerServer(
        workspace=tmp_path,
        socket_path=tmp_path / "c",
        docker_socket=tmp_path / "d",
        state_path=tmp_path / "leases.json",
        network="test",
        allowed_uid=os.getuid(),
        socket_gid=os.getgid(),
        workload_uid=os.getuid(),
        workload_gid=os.getgid(),
    )
    request = WorkloadStartRequest(
        server._workspace_id,
        "computer@release",
        "computer",
        "formal",
        "tx",
        "gen",
        "test@sha256:" + "c" * 64,
        ("run",),
        (("web", 8080),),
        (),
        ("web", "/health", 5.0),
        (128, 1.0, 32),
    )
    lease = _request_lease(request, OLD)
    server._leases[_lease_key(lease)] = asdict(lease)
    server._save_leases()
    return server, request, lease


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "restart",
        "shutdown",
        "create_failed",
        "foreign",
        "generic",
        "busy",
        "still_present",
        "no_lease",
        "no_mounts",
        "wrong_id",
    ],
)
async def test_rwlayer(workload, tmp_path, case):
    server, request, lease = workload
    if case == "no_lease":
        server._leases.clear()
    labels = {
        "com.akashic.workload": "true",
        "com.akashic.workspace": request.workspace_id,
        "com.akashic.plugin": "other" if case == "foreign" else request.plugin_id,
        "com.akashic.workload.name": request.workload,
        "com.akashic.workload.mode": request.mode,
        "com.akashic.spec": request.spec_digest,
    }
    mounts = [
        {"Type": "bind", "Source": "/data", "Destination": "/profile", "RW": True}
    ]
    old = {"Id": OLD, "Labels": labels, "Mounts": mounts}
    if case == "no_mounts":
        del old["Mounts"]
    deletes = []
    present = True

    def respond(method, path):
        nonlocal present
        if path.startswith("/containers/json?all=1"):
            return 200, [old] if present else []
        if path.startswith("/containers/json?all=0"):
            return 200, [{"Id": NEW}] if case == "busy" else []
        if path == f"/containers/{NEW}/json":
            return 200, {"Mounts": mounts}
        if path == f"/containers/{OLD}/json":
            if not present:
                return 404, {}
            cid = NEW if case == "wrong_id" else OLD
            msg = f"RWLayer of container {cid} is unexpectedly nil"
            return 500, {"message": "unavailable" if case == "generic" else msg}
        if method == "DELETE":
            deletes.append(path)
            present = case == "still_present"
            return 204, None
        if path.startswith("/containers/create?"):
            return (
                (500, {"message": "create failed"})
                if case == "create_failed"
                else (201, {"Id": NEW})
            )
        if path == f"/containers/{NEW}/start":
            return 204, None
        return 400, {"message": path}

    async def docker(reader, writer):
        method, url, _ = (await reader.readline()).decode().split()
        headers = await reader.readuntil(b"\r\n\r\n")
        for line in headers.splitlines():
            if line.lower().startswith(b"content-length:"):
                await reader.readexactly(int(line.split(b":")[1]))
        code, body = respond(method, "/" + url.split("/", 2)[2])
        data = json.dumps(body).encode() if body is not None else b""
        writer.write(
            f"HTTP/1.1 {code} reply\r\nContent-Length: {len(data)}\r\n\r\n".encode()
            + data
        )
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    async with (
        await asyncio.start_unix_server(docker, tmp_path / "d"),
        await asyncio.start_unix_server(server._handle, tmp_path / "c"),
    ):
        client = UnixWorkloadController(tmp_path / "c")
        if case == "restart":
            receipt = await client.start(request)
            assert (
                receipt.lease.container_id == NEW
                and receipt.adopted_from_generation is None
            )
        elif case == "shutdown":
            await server._stop_owned_workloads()
            assert not server._leases
            assert (await client.stop(lease)).mounts_released
        elif case == "create_failed":
            with pytest.raises(WorkloadStartRejected, match="create failed"):
                await client.start(request)
            assert not server._leases
        else:
            with pytest.raises(RuntimeError) as failure:
                await client.start(request)
            assert not isinstance(failure.value, WorkloadStartRejected)
            if case != "no_lease":
                assert server._leases[_lease_key(lease)] == asdict(lease)
            if case not in ("busy", "still_present"):
                assert not deletes
                return
        assert deletes == [f"/containers/{OLD}?v=1&force=1"]
        record = server._stopped[_stop_key(lease)]
        assert record["sources"] == ["/data"]
        assert record["complete"] is (case not in ("busy", "still_present"))
        if case == "busy":
            with pytest.raises(RuntimeError, match="mount"):
                await client.start(request)
            assert server._leases[_lease_key(lease)] == asdict(lease)


@pytest.mark.asyncio
async def test_disconnected_peer(workload, monkeypatch):
    server, _, _ = workload
    monkeypatch.setattr(server, "_check_peer", lambda writer: None)
    writer = Mock(
        drain=AsyncMock(side_effect=BrokenPipeError),
        wait_closed=AsyncMock(side_effect=ConnectionResetError),
    )
    await server._handle(AsyncMock(readline=AsyncMock(return_value=b"")), writer)
    writer.close.assert_called_once()

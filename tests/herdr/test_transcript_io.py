from pathlib import Path

import pytest

from plugins.herdr.client import LocalHerdrClient
from plugins.herdr.protocol import HerdrError, MachineConfig
from plugins.herdr.remote_bridge import RemoteHerdrClient


@pytest.mark.asyncio
@pytest.mark.parametrize("bridge", [False, True])
async def test_transcript_pages_preserve_a_large_record_across_writes(tmp_path: Path, bridge: bool) -> None:
    machine = MachineConfig("local", "Local", session="test-record-pages")
    client = (
        RemoteHerdrClient(machine, local_on_host=True, mcp_socket_path=str(tmp_path / "test.sock"))
        if bridge else LocalHerdrClient(machine)
    )
    target = tmp_path / "transcript.jsonl"
    path = str(target)
    first = b'{"text":"before"}\n'
    big = b'{"text":"' + b'x' * (5 * 1024 * 1024) + "结束".encode() + b'"}\n'
    last = b"x" * 16383 + b"\n"
    try:
        # 1. 未收齐的行大于普通页面和原有补读上限。游标与上一页都不能丢。
        _ = target.write_bytes(first + big[:-5])
        pending = await client.read_file_slice(path, len(first), 16384)
        assert pending["offset"] == len(first) and pending["data"] == b""
        tail = await client.read_file_tail(path, max_bytes=16384)
        assert tail["end_offset"] == len(first) and tail["data"] == first

        # 2. 原位续写后从同一游标收齐跨页记录。尾页恰好卡在行首。
        with target.open("ab") as stream:
            _ = stream.write(big[-5:] + last)
        complete = await client.read_file_slice(path, pending["offset"], 16384)
        assert complete["data"] == big
        assert (await client.read_file_slice(path, complete["offset"]))["data"] == last
        newest = await client.read_file_tail(path, max_bytes=16384)
        assert newest["data"] == last and newest["start_offset"] == complete["offset"]
        older = await client.read_file_tail(path, newest["start_offset"], max_bytes=16384)
        assert older["data"] == big and older["start_offset"] == len(first)
        assert older["has_older"] and older["end_offset"] == newest["start_offset"]

        # 3. 超过轻桥单帧预算时，两端都明确失败，不返回残片或错误游标。
        with target.open("wb") as stream:
            _ = stream.seek(16 * 1024 * 1024)
            _ = stream.write(b"\n")
        with pytest.raises(HerdrError) as error:
            await client.read_file_slice(path)
        assert error.value.code == "too_large"
        with pytest.raises(HerdrError) as error:
            await client.read_file_tail(path)
        assert error.value.code == "too_large"
    finally:
        if isinstance(client, RemoteHerdrClient):
            await client.close()

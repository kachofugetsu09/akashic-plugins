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


def test_chunked_snapshot_and_no_rescan_of_incomplete_record(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import hashlib
    import json
    from typing import BinaryIO

    from plugins.herdr import transcript_io as reader

    path = tmp_path / "rollout.jsonl"
    prefix = b'{"type":"compacted","payload":{"replacement_history":"'
    with path.open("wb") as out:
        out.write(b"{}\r\n" + prefix)
        for _ in range(20):
            out.write(b"x" * 1048576)
        out.write(b'"}}')
    sizes: list[int] = []
    read = reader._read_at

    def measured(stream: BinaryIO, start: int, end: int) -> bytes:
        sizes.append(end - start)
        return read(stream, start, end)

    monkeypatch.setattr(reader, "_read_at", measured)
    tail = reader.read_chat_block(str(path))
    assert tail["end_offset"] == 4 and tail["data"] == b"{}\r\n"
    assert max(sizes) <= 256 * 1024
    sizes.clear()
    assert reader.read_chat_block(str(path), offset=4)["offset"] == 4
    assert sum(sizes) < 1024
    with path.open("ab") as out:
        out.write(b"\n")
    for kwargs in ({"offset": 4}, {"before": -1}):
        sizes.clear()
        block = reader.read_chat_block(str(path), **kwargs)
        assert max(sizes) <= 256 * 1024 and len(block["data"]) < 160
        assert json.loads(block["data"])["payload"]["id"] == "compact:4"
        assert block["previous"] == tail["cursor"]
        assert block["stamp"] == hashlib.sha256(b"x" * 125 + b'"}}').hexdigest()


def test_multiblock_records_are_reversible(tmp_path: Path) -> None:
    from plugins.herdr.transcript_io import read_chat_block
    from plugins.herdr.turn_pages import records

    path = tmp_path / "rows.jsonl"
    expected = []
    with path.open("wb") as out:
        for size in [0, 1, 15, 131071, 262143, 262144, 262145, 400000, 999, 0]:
            start = out.tell()
            line = b"x" * size + b"\n"
            out.write(line)
            expected.append((start, out.tell(), line))
    before = path.stat().st_size
    backward = []
    while before:
        page = read_chat_block(str(path), before=before)
        assert page["start_offset"] < before == page["end_offset"]
        before = page["start_offset"]
        backward[:0] = records(page)
    offset = 0
    forward = []
    while offset < path.stat().st_size:
        page = read_chat_block(str(path), offset=offset)
        assert page["offset"] > offset
        offset = page["offset"]
        forward.extend(records(page))
    assert backward == expected == forward

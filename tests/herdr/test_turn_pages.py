"""The byte cursor, not just the visible rows, must land at a prompt."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from plugins.herdr.protocol import normalize_snapshot
from plugins.herdr.service import HerdrService


def service(root: Path, path: Path, agent: str = "codex") -> HerdrService:
    svc = HerdrService(root / "data", local_session="turn-pages")
    local = svc.registry.get("local")
    assert local is not None
    svc._snapshots["local"] = normalize_snapshot(local, {
        "workspaces": [{"workspace_id": "w"}],
        "tabs": [{"workspace_id": "w", "tab_id": "t"}],
        "panes": [{"pane_id": "p", "tab_id": "t", "agent": agent, "agent_status": "working",
                   "agent_session": {"agent": agent, "kind": "path", "value": str(path)}}],
    })
    return svc


def record(**payload: Any) -> bytes:
    return json.dumps({"type": "response_item", "payload": payload}).encode() + b"\n"


def msg(n: int, role: str = "user") -> bytes:
    return record(type="message", role=role, id=f"m{n}", content=[{"type": "input_text", "text": f"msg{n}"}])


def call(n: int) -> bytes:
    return record(type="function_call", name="read", arguments="{}", id=f"t{n}", call_id=f"c{n}")


def result(n: int, size: int = 0) -> bytes:
    return record(type="function_call_output", call_id=f"c{n}", output="x" * size + f"end{n}")


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["user", "assistant"])
@pytest.mark.parametrize("compact", [False, True])
async def test_complete_second_tool_at_physical_edge(tmp_path: Path, role: str, compact: bool) -> None:
    path = tmp_path / "codex.jsonl"
    # Both the old 256 KiB window and a smaller block begin inside result1.
    prefix = msg(0) + call(0) + result(0, 300_000)
    one = msg(1) + call(1) + result(1, 300_000) + call(2) + result(2)
    two = msg(2, role) + call(3) + result(3)
    path.write_bytes(prefix + one + two)
    svc = service(tmp_path, path)
    try:
        before = -1
        pages = []
        while before:
            options: dict[str, Any] = {"compact": True} if compact else {}
            page = await svc.get_chat("local", "p", mode="tail", before=before, limit=2, **options)
            assert page["end_offset"] == (path.stat().st_size if before < 0 else before)
            before = page["start_offset"]
            assert page["has_older"] == bool(before)
            assert all(row["tool"]["done"] for row in page["items"] if row["kind"] == "tool")
            pages.append((before, [row["id"] for row in page["items"]]))
            assert len(pages) <= 3
        first = ["m1", "t1", "t2"]
        second = ["m2", "t3"]
        expected = ([(len(prefix + one), second), (len(prefix), first)] if role == "user"
                    else [(len(prefix), first + second)])
        assert pages == [*expected, (0, ["m0", "t0"])]
    finally:
        await svc.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("bridge", [False, True])
async def test_fold_expand_and_resume(tmp_path: Path, bridge: bool) -> None:
    from plugins.herdr.remote_bridge import RemoteHerdrClient

    path = tmp_path / "codex.jsonl"
    svc = service(tmp_path, path)
    if bridge:
        local = svc.registry.get("local")
        assert local is not None
        svc._clients["local"] = RemoteHerdrClient(
            local, local_on_host=True, mcp_socket_path=str(tmp_path / "test.sock"),
        )

    async def read(**kwargs: Any) -> dict[str, Any]:
        return await svc.get_chat("local", "p", compact=True, **kwargs)

    prefix = msg(0)
    complete = prefix + msg(1) + b"".join(call(i) + result(i, 64_000) for i in range(180)) + call(180) + call(181)
    path.write_bytes(complete + result(181, 600_000)[:-1])
    try:
        page = await read(mode="tail")
        assert (page["start_offset"], page["offset"]) == (len(prefix), len(complete))
        rows = page["items"]
        assert len(json.dumps(rows)) < 12_000
        assert rows[0]["id"] == "m1" and [r["tool"]["done"] for r in rows[-2:]] == [False, False]
        while (steps := next((r for r in rows if "steps" in r), None)):
            before, limit, skip, stamp = steps["steps"]
            more = await read(mode="tail", before=before, limit=limit, expand=skip, cursor=stamp)
            assert 0 < len(more["items"]) <= 65
            assert steps["step_count"] == sum(r.get("step_count", 1) for r in more["items"])
            index = rows.index(steps)
            rows[index:index + 1] = more["items"]
        assert [row["id"] for row in rows] == ["m1", *(f"t{i}" for i in range(182))]
        full = await read(detail=(*rows[80]["detail"], "t79"), cursor=page["cursor"], through=page["offset"])
        assert full["items"][0]["tool"]["result"] == "x" * 64_000 + "end79"
        assert (await read(from_offset=page["offset"], cursor=page["cursor"]))["items"] == []
        with path.open("ab") as stream:
            stream.write(b"\n" + result(180))
        one = await read(from_offset=page["offset"], cursor=page["cursor"])
        assert one["items"][0]["id"] == "t181" and one["items"][0]["tool"]["done"]
        assert one["offset"] < one["size"]
        two = await read(from_offset=one["offset"], cursor=one["cursor"])
        assert two["items"][0]["id"] == "t180" and two["items"][0]["tool"]["done"]
        assert two["offset"] == two["size"]
        # A second reader can lag behind or reconnect after loss of server memory.
        svc._pending_tools.clear()
        replay = await read(from_offset=page["offset"], cursor=page["cursor"])
        assert replay["items"] == one["items"]
        path.write_bytes(b"\n" * two["offset"] + msg(2))
        reset = await read(from_offset=two["offset"], cursor=two["cursor"], limit=1)
        assert reset["reset"] and [i["id"] for i in reset["items"]] == ["m2"]
        path.write_bytes(b"")
        empty = await read(from_offset=reset["offset"], cursor=reset["cursor"])
        assert empty["reset"] and empty["offset"] == 0
    finally:
        await svc.close()


@pytest.mark.asyncio
async def test_claude_tool_result_is_not_an_input(tmp_path: Path) -> None:
    def line(uid: str, role: str, content: Any) -> bytes:
        return json.dumps({"uuid": uid, "type": role, "message": {"role": role, "content": content}}).encode() + b"\n"

    path = tmp_path / "claude.jsonl"
    prefix = line("old", "user", "earlier")
    path.write_bytes(prefix + line("user", "user", "question")
                     + line("call", "assistant", [{"type": "tool_use", "id": "tool", "name": "Read", "input": {}}])
                     + line("result", "user", [{"type": "tool_result", "tool_use_id": "tool", "content": "x" * 500_000}])
                     + line("answer", "assistant", "finished"))
    svc = service(tmp_path, path, "claude")
    try:
        page = await svc.get_chat("local", "p", mode="tail", limit=1, compact=True)
        assert page["start_offset"] == len(prefix)
        assert [r["kind"] for r in page["items"]] == ["user", "tool", "assistant"]
        item = page["items"][1]
        full = await svc.get_chat("local", "p", compact=True, detail=(*item["detail"], item["id"]))
        assert len(full["items"][0]["tool"]["result"]) == 500_000
    finally:
        await svc.close()


@pytest.mark.asyncio
async def test_wait_output_and_interleaved_process(tmp_path: Path) -> None:
    path = tmp_path / "codex.jsonl"
    path.write_bytes(msg(1) + b"".join(call(n) + result(n) + msg(n + 10, "assistant") for n in range(120))
                     + record(type="custom_tool_call", name="exec", id="js", call_id="cell",
                              input='text(await tools.exec_command({cmd:"make"}))')
                     + record(type="custom_tool_call_output", call_id="cell", output="Script running with cell ID g2:5\nOutput:\n"))
    svc = service(tmp_path, path)
    try:
        page = await svc.get_chat("local", "p", mode="tail", compact=True)
        assert page["items"][0]["id"] == "m1" and len(page["items"]) < 24
        assert not page["items"][-1]["tool"]["done"]
        with path.open("ab") as stream:
            stream.write(record(type="function_call", call_id="waiter", name="wait", arguments='{"cell_id":"g2:5"}')
                         + record(type="function_call_output", call_id="waiter",
                                  output=json.dumps({"exit_code": 0, "output": "Y" * 8000})))
        delta = await svc.get_chat("local", "p", from_offset=page["offset"], cursor=page["cursor"], compact=True)
        tool, = delta["items"]
        assert tool["id"] == page["items"][-1]["id"]
        full = await svc.get_chat("local", "p", compact=True, detail=(*tool["detail"], tool["id"]))
        assert full["items"][0]["tool"]["result"] == "Y" * 8000
    finally:
        await svc.close()


@pytest.mark.asyncio
async def test_agy_parallel_results_and_rewind(tmp_path: Path) -> None:
    def line(step: int, kind: str, **data: Any) -> bytes:
        return json.dumps({"type": kind, "step_index": step, **data}).encode() + b"\n"

    path = tmp_path / "transcript.jsonl"
    path.write_bytes(line(0, "USER_INPUT", content="start")
                     + line(1, "PLANNER_RESPONSE", tool_calls=[{"name": "read_file"}, {"name": "run_command"}])
                     + line(2, "GENERIC", content="first")
                     + line(3, "GENERIC", content="second" * 2000))
    svc = service(tmp_path, path, "agy")
    try:
        page = await svc.get_chat("local", "p", mode="tail", compact=True, limit=1)
        assert [r["kind"] for r in page["items"]] == ["user", "tool", "tool"]
        second = page["items"][2]
        full = await svc.get_chat("local", "p", compact=True, detail=(*second["detail"], second["id"]))
        assert full["items"][0]["tool"]["result"] == "second" * 2000
        with path.open("ab") as stream:
            stream.write(line(1, "PLANNER_RESPONSE", content="replacement"))
        page = await svc.get_chat("local", "p", compact=True, from_offset=page["offset"], cursor=page["cursor"])
        assert page["reset"] and [i["kind"] for i in page["items"]] == ["user", "assistant"]
    finally:
        await svc.close()


@pytest.mark.asyncio
async def test_spill_replay_cache_and_duplicate_poll(tmp_path: Path) -> None:
    import asyncio

    path = tmp_path / "codex.jsonl"
    # Structured results cannot be abbreviated by the transport. Force the
    # bounded forward replay and put a running call across its block boundary.
    outputs = [record(type="function_call_output", call_id=f"c{i}",
                      output=json.dumps({"exit_code": 0, "output": "X" * 700_000 + str(i)})) for i in range(5)]
    prefix = msg(0)
    path.write_bytes(prefix + msg(1) + b"".join(call(i) for i in range(6)) + b"".join(reversed(outputs)))
    svc = service(tmp_path, path)
    try:
        for compact in (False, True):
            page = await svc.get_chat("local", "p", mode="tail", limit=1, compact=compact)
            assert page["start_offset"] == len(prefix)
            assert [r["id"] for r in page["items"]] == ["m1", *(f"t{i}" for i in range(6))]
            assert [r["tool"]["done"] for r in page["items"][1:]] == [True] * 5 + [False]
        cached = await svc.get_chat("local", "p", mode="tail", limit=1, compact=True)
        assert cached == page
        with path.open("ab") as stream:
            stream.write(result(5))
        a, b = await asyncio.gather(*(svc.get_chat("local", "p", from_offset=page["offset"],
                                                  cursor=page["cursor"], compact=True) for _ in range(2)))
        assert a["items"] == b["items"] and a["items"][0]["tool"]["done"]
        assert not cached["items"][-1]["tool"]["done"]
        assert (await svc.get_chat("local", "p", mode="tail", limit=1, compact=True))["items"][-1]["tool"]["done"]
    finally:
        await svc.close()


@pytest.mark.asyncio
async def test_followup_input_while_call_in_flight(tmp_path: Path) -> None:
    path = tmp_path / "codex.jsonl"
    prefix = msg(0) + call(0) + result(0)
    path.write_bytes(prefix + msg(1) + call(1) + msg(2) + call(2) + result(2, 400_000) + result(1))
    svc = service(tmp_path, path)
    try:
        page = await svc.get_chat("local", "p", mode="tail", limit=1, compact=True)
        assert page["start_offset"] == len(prefix)
        assert [r["id"] for r in page["items"]] == ["m1", "t1", "m2", "t2"]
        assert page["items"][1]["tool"]["result"] == "end1"
    finally:
        await svc.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("bridge", [False, True])
async def test_snapshot_at_both_edges_and_unfinished_tail(tmp_path: Path, bridge: bool) -> None:
    from plugins.herdr.remote_bridge import RemoteHerdrClient

    path = tmp_path / "rollout.jsonl"
    head = msg(1) + call(1)
    ts = "2026-01-01T12:34:56Z"
    prefix = f'{{"timestamp":"{ts}","ordinal":17,"type":"compacted","payload":{{"message":"'.encode()
    with path.open("wb") as out:
        out.write(head + prefix)
        for _ in range(18):
            out.write(b"x" * 1048576)
        out.write(b'"}}')
    svc = service(tmp_path, path)
    if bridge:
        cfg = svc.registry.get("local")
        assert cfg
        svc._clients["local"] = RemoteHerdrClient(cfg, local_on_host=True, mcp_socket_path=str(tmp_path / "test.sock"))

    async def read(**kwargs: Any) -> dict[str, Any]:
        return await svc.get_chat("local", "p", compact=True, **kwargs)

    try:
        page = await read(mode="tail")
        assert page["offset"] == len(head)
        assert not page["items"][-1]["tool"]["done"]
        opts = {"from_offset": page["offset"], "cursor": page["cursor"]}
        assert (await read(**opts))["offset"] == len(head)
        with path.open("ab") as out:
            out.write(b"\n")
            edge = out.tell()
            out.write(result(1, 12000) + msg(2, "assistant"))
        block = await svc._client_for("local").chat_block(str(path), before=edge)
        assert block["start_offset"] == len(head) and len(block["data"]) < 180
        assert block["lengths"] == {"0": edge - len(head)}
        delta = await read(**opts)
        assert delta["offset"] == edge and block["cursor"] == delta["cursor"]
        assert delta["items"] == [{"id": f"compact:{len(head)}", "kind": "notice", "time": ts, "text": "上下文已压缩"}]
        svc._pending_tools.clear()
        update = await read(from_offset=edge, cursor=delta["cursor"])
        assert [row["id"] for row in update["items"]] == ["t1", "m2"]
        assert update["items"][0]["detail"] == [len(msg(1)), edge]
        page = await read(mode="tail")
        assert [i["kind"] for i in page["items"]] == ["user", "tool", "notice", "assistant"]
        assert page["items"][1]["tool"]["done"]
        replacement = tmp_path / "replacement"
        replacement.write_bytes(msg(7) + b"\n" * page["offset"])
        replacement.replace(path)
        assert (await read(from_offset=page["offset"], cursor=page["cursor"]))["reset"]
    finally:
        await svc.close()


@pytest.mark.asyncio
async def test_long_turn_bounded_prepend_and_evicted_fold(tmp_path: Path) -> None:
    path = tmp_path / "rollout.jsonl"
    with path.open("wb") as out:
        out.write(msg(0) + msg(1))
        for i in range(1200):
            out.write(call(i) + result(i))
            if i == 1030:
                out.write(msg(2, "assistant"))
        out.write(call(1200))
    svc = service(tmp_path, path)

    async def read(**kwargs: Any) -> dict[str, Any]:
        return await svc.get_chat("local", "p", compact=True, mode="tail", **kwargs)

    try:
        pages = []
        page = await read()
        assert page["start_offset"] > len(msg(0) + msg(1))
        assert "m2" in {i["id"] for i in page["items"]}
        assert not page["items"][-1]["tool"]["done"]
        tail = page
        with path.open("ab") as out:
            out.write(result(1200))
        while True:
            items = list(page["items"])
            while step := next((i for i in items if i.get("steps")), None):
                svc._folded_pages.clear()
                end, limit, skip, cursor = step["steps"]
                part = await read(before=end, limit=limit, expand=skip, cursor=cursor)
                index = items.index(step)
                items[index:index + 1] = part["items"]
            assert len(items) <= 800
            pages[:0] = [r["id"] for r in items]
            if not page["has_older"]:
                break
            before = page["start_offset"]
            page = await read(before=before, limit=120, cursor=tail["cursor"], through=tail["offset"])
            assert page["end_offset"] == before > page["start_offset"]
        assert pages == ["m0", "m1", *(f"t{i}" for i in range(1031)), "m2", *(f"t{i}" for i in range(1031, 1201))]
        delta = await svc.get_chat("local", "p", compact=True, from_offset=tail["offset"], cursor=tail["cursor"])
        assert delta["items"][0]["tool"]["done"]
    finally:
        await svc.close()


@pytest.mark.asyncio
async def test_hard_cut_with_filtered_history_and_missing_call(tmp_path: Path) -> None:
    path = tmp_path / "rollout.jsonl"
    prefix = msg(1) + call(1)
    path.write_bytes(prefix + b'{"ignored":true}\n' * 22000 + result(1) + msg(2, "assistant"))
    svc = service(tmp_path, path)
    try:
        page = await svc.get_chat("local", "p", compact=True, mode="tail")
        orphan, reply = page["items"]
        assert orphan["orphan"] and orphan["tool"]["id"] == "c1" and orphan["tool"]["done"]
        assert reply["id"] == "m2"
        assert page["start_offset"] > len(prefix)
        before = page["start_offset"]
        middle = await svc.get_chat("local", "p", compact=True, mode="tail", before=before)
        assert middle["items"][0]["kind"] == "notice" and 0 < middle["start_offset"] < before
        oldest = await svc.get_chat("local", "p", compact=True, mode="tail", before=middle["start_offset"])
        assert oldest["items"][1]["tool"]["id"] == "c1"
        assert oldest["items"][1]["call_offset"] == len(msg(1))
        assert not oldest["has_older"]
    finally:
        await svc.close()


@pytest.mark.asyncio
async def test_large_non_snapshot_preserves_user_status_and_following_text(tmp_path: Path) -> None:
    path = tmp_path / "rollout.jsonl"
    with path.open("wb") as out:
        out.write(b'{"type":"response_item","payload":{"type":"message","role":"user","content":[{"type":"input_text","text":"start')
        for _ in range(17):
            out.write(b"x" * 1048576)
        out.write(b'"}],"id":"human"}}\n' + call(3))
        out.write(b'{"type":"response_item","payload":{"type":"function_call_output","output":"failed')
        for _ in range(17):
            out.write(b"y" * 1048576)
        out.write(b'","call_id":"c3","is_error":true}}\n' + msg(4, "assistant"))
    svc = service(tmp_path, path)
    try:
        page = await svc.get_chat("local", "p", compact=True, mode="tail")
        assert page["offset"] == path.stat().st_size and len(json.dumps(page["items"])) < 10000
        rows = {row["id"]: row for row in page["items"]}
        assert rows["human"]["text"].startswith("start") and "截断" in rows["human"]["text"]
        assert rows["t3"]["tool"]["done"] and rows["t3"]["tool"]["is_error"] and "detail" not in rows["t3"]
        assert "m4" in rows and any("16 MiB" in row.get("text", "") for row in rows.values())
    finally:
        await svc.close()

"""回放 Codex 跨分片的命令、等待、回执和中断。"""
from __future__ import annotations

import json
from typing import Any

from plugins.herdr.adapters import parse_codex_chunk


def _call(kind: str, call_id: str, **data: Any) -> bytes:
    payload = {"type": kind, "call_id": call_id, **data}
    return (json.dumps({"type": "response_item", "payload": payload}) + "\n").encode()


def _event(kind: str, **data: Any) -> bytes:
    return (json.dumps({"type": "event_msg", "payload": {"type": kind, **data}}) + "\n").encode()


def _end(pid: int, code: int, **data: Any) -> bytes:
    return _event("item_completed", item={
        "type": "CommandExecution", "id": f"exec-{pid}", "process_id": str(pid),
        "command": ["/bin/zsh", "-lc", "make"], "cwd": "file:///work/a%20b",
        "exit_code": code, "aggregated_output": f"\x1b[32mjob {pid}\x1b[0m", **data,
    })


def test_parallel_background_commands_finish_in_reverse_order_after_interrupt() -> None:
    pending: dict[str, dict[str, Any]] = {}
    start = _call("custom_tool_call", "c", name="exec", id="js", input=(
        'await Promise.all([tools.exec_command({cmd:"make"}), tools.exec_command({cmd:"make"})])'
    ))
    early = _call("custom_tool_call_output", "c", output=json.dumps([
        {"session_id": 11, "output": "start"}, {"session_id": 12, "output": ""},
    ]))
    first = parse_codex_chunk(start + early + _event("turn_aborted"), pending)
    assert [i["kind"] for i in first] == ["tool", "tool", "notice"]
    assert all(not i["tool"]["done"] for i in first[:2])
    assert first[0]["tool"]["result"] == "start"

    failed, ok = parse_codex_chunk(_end(12, 9) + _end(11, 0) + _end(12, 9), pending)
    assert failed["id"] == "js#1" and failed["tool"]["exit_code"] == 9
    assert failed["tool"]["done"] and failed["tool"]["is_error"]
    assert failed["tool"]["result"] == "job 12"
    assert ok["id"] == "js#0" and not ok["tool"]["is_error"]
    assert ok["tool"]["input"]["workdir"] == "/work/a b"


def test_wait_links_back_to_cell_and_cannot_overwrite_command_failure() -> None:
    pending: dict[str, dict[str, Any]] = {}
    call = _call("custom_tool_call", "cell", name="exec", id="js", input=(
        'text(await tools.exec_command({cmd:"make",sandbox_permissions:"require_escalated",justification:"build"}))'
    ))
    running = _call("custom_tool_call_output", "cell", output="Script running with cell ID g2:5\nOutput:\n")
    notice, row = parse_codex_chunk(call + running, pending)
    assert "build" in notice["text"] and not row["tool"]["done"]
    wait = _call("function_call", "w", name="wait", arguments='{"cell_id":"g2:5"}')
    done = _call("function_call_output", "w", output='{"exit_code":0,"output":"JS result"}')
    final, = parse_codex_chunk(wait + _end(7, 2) + done, pending)
    assert final["id"] == row["id"] and final["tool"]["exit_code"] == 2
    assert final["tool"]["result"] == "job 7"
    orphan, rejected = parse_codex_chunk(_end(2, 1, status="declined", aggregated_output=""), {})
    assert orphan["tool"]["is_error"] and "未获批准" in rejected["text"]


def test_delayed_non_shell_cell_keeps_original_tool_id_across_waits() -> None:
    pending: dict[str, dict[str, Any]] = {}
    start = _call("custom_tool_call", "c", name="exec", id="js", input="text(await tools.lookup({}))")
    header = [{"type": "input_text", "text": "Script running with cell ID g1:9\nOutput:\n"}]
    row, = parse_codex_chunk(start + _call("custom_tool_call_output", "c", output=header), pending)
    for key in ["w1", "w2"]:
        wait = _call("function_call", key, name="wait", arguments={"cell_id": "g1:9"})
        assert not parse_codex_chunk(wait, pending)
        out = header if key == "w1" else "Script completed\nOutput:\nanswer"
        updates = parse_codex_chunk(_call("function_call_output", key, output=out), pending)
        if key == "w1":
            assert not updates and not row["tool"]["done"]
        else:
            assert len(updates) == 1 and updates[0]["id"] == row["id"]
            assert updates[0]["tool"]["done"] and updates[0]["tool"]["result"] == "answer"

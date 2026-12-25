from typing import Any

from plugins.herdr.tools import Read, _chat


def test_read_reports_actual_tool_outcome_without_dumping_outputs_or_duplicate_events() -> None:
    pending = {"kind": "tool", "id": "x", "tool": {"name": "exec", "done": False}}
    chat = {"items": [
        pending,
        {"kind": "thinking", "text": "private"},
        {"kind": "tool", "id": "x", "tool": {
            "name": "exec", "summary": "pytest", "result": "\x1b[31mtest failed\x1b[0m",
            "is_error": True, "done": True, "exit_code": 1,
        }},
        {**pending, "id": "y"},
    ], "offset": 400}
    read = Read.model_validate({"pane_id": "p"})
    failed, working = _chat(chat, read)["items"]
    assert failed == {"role": "tool", "name": "exec", "text": "pytest", "done": True, "failed": True, "exit_code": 1}
    assert not working["done"] and "failed" not in working
    read.include_tool_results = True
    assert _chat(chat, read)["items"][0]["result"] == "test failed"


def test_output_excerpt_and_summary_share_the_read_budget() -> None:
    read = Read.model_validate({"pane_id": "p", "max_chars": 500, "include_tool_results": True})
    tool: dict[str, Any] = {"name": "exec", "summary": "x" * 498, "result": "answer", "done": True, "exit_code": 0}
    chat = {"items": [{"kind": "tool", "tool": tool}], "offset": 12}
    reply = _chat(chat, read)
    row, = reply["items"]
    assert row["exit_code"] == 0 and not row["failed"]
    assert len(row["result"]) + len(row["text"]) <= read.max_chars
    assert reply["truncated"] and row["result_truncated"]
    tool["summary"] = "pytest"
    tool["result"] = "start" + "." * 2000 + "finish"
    read.max_chars = 8000
    row, = _chat(chat, read)["items"]
    assert len(row["result"]) <= 1200 and row["result"].startswith("start") and row["result"].endswith("finish")

"""验证 Codex V8 JS isolate 工具解包、Agy 双重 JSON 参数解包、模型目录与设置提取。"""
from __future__ import annotations

import json
import tomllib
from typing import Any

from plugins.herdr.adapters import build_launch_args, parse_agy_chunk, parse_codex_chunk
from plugins.herdr.codex_model import _is_idle_prompt_ready
from plugins.herdr.model_catalog import PROBE_SOURCE


def test_codex_passes_only_pane_identity_to_the_managed_stdio_bridge() -> None:
    script = '/opt/test "Herdr"/mcp-server.py'
    args = build_launch_args("codex", mcp_script_path=script)
    config = tomllib.loads("\n".join(args[i + 1] for i, arg in enumerate(args) if arg == "-c"))
    bridge = config["mcp_servers"]["akashic"]
    assert bridge["args"] == [script]
    assert set(bridge["env_vars"]) == {"HERDR_PANE_ID", "HC_TERMINAL_ID", "AKASHIC_HERDR_PANE_ID"}
    assert "env" not in bridge
    assert not any("mcp_servers" in arg for arg in build_launch_args("codex"))


def test_codex_unwraps_exec_apply_patch_and_exec_command_with_chunk_id_output() -> None:
    lines = [
        json.dumps({"type": "turn_context", "payload": {"model": "gpt-6.2-sol", "effort": "high", "cwd": "/home/huashen/test"}}),
        json.dumps({
            "type": "response_item",
            "timestamp": "2026-12-09T13:40:00Z",
            "payload": {
                "type": "custom_tool_call",
                "id": "ctc_1",
                "call_id": "call_1",
                "name": "exec",
                "input": 'text(await tools.apply_patch("*** Begin Patch\\n*** Add File: codex-write-demo-20261209.txt\\n+你好！\\n*** End Patch"))',
            },
        }),
        json.dumps({
            "type": "response_item",
            "timestamp": "2026-12-09T13:40:01Z",
            "payload": {
                "type": "custom_tool_call_output",
                "call_id": "call_1",
                "output": [
                    {"type": "input_text", "text": "Script completed\nWall time 0.1 seconds\nOutput:\n"},
                    {"type": "input_text", "text": "{}"},
                ],
            },
        }),
        json.dumps({
            "type": "response_item",
            "timestamp": "2026-12-09T13:40:02Z",
            "payload": {
                "type": "custom_tool_call",
                "id": "ctc_2",
                "call_id": "call_2",
                "name": "exec",
                "input": 'text(await tools.exec_command({cmd:"cat /home/huashen/codex-write-demo-20261209.txt"}))',
            },
        }),
        json.dumps({
            "type": "response_item",
            "timestamp": "2026-12-09T13:40:03Z",
            "payload": {
                "type": "custom_tool_call_output",
                "call_id": "call_2",
                "output": [
                    {"type": "input_text", "text": "Script completed\nWall time 0.1 seconds\nOutput:\n"},
                    {"type": "input_text", "text": json.dumps({"chunk_id": "da0ad0", "wall_time_seconds": 0.00001, "exit_code": 0, "original_token_count": 18, "output": "你好！测试消息\n"})},
                ],
            },
        }),
    ]
    pending: dict[str, dict[str, Any]] = {}
    settings: dict[str, Any] = {}
    items = parse_codex_chunk(("\n".join(lines) + "\n").encode("utf-8"), pending, settings)

    assert settings["model"] == "gpt-6.2-sol"
    assert settings["effort"] == "high"
    assert len(items) == 2

    t0 = items[0]["tool"]
    assert t0["name"] == "apply_patch"
    assert t0["summary"] == "codex-write-demo-20261209.txt"
    assert "+++ b/codex-write-demo-20261209.txt" in (t0["result"] or "")
    assert t0["done"] is True and t0["is_error"] is False

    t1 = items[1]["tool"]
    assert t1["name"] == "Bash"
    assert t1["input"]["command"] == "cat /home/huashen/codex-write-demo-20261209.txt"
    assert t1["summary"] == "cat /home/huashen/codex-write-demo-20261209.txt"
    assert t1["result"] == "你好！测试消息"
    assert "chunk_id" not in (t1["result"] or "")
    assert t1["done"] is True and t1["is_error"] is False


def test_agy_decodes_double_json_args_and_extracts_model_and_fifo() -> None:
    lines = [
        json.dumps({
            "step_index": 0,
            "type": "USER_INPUT",
            "created_at": "2026-12-09T01:00:00Z",
            "content": "<USER_REQUEST>\n读一下 hello.txt\n<ADDITIONAL_METADATA>\nlocal time\n<USER_SETTINGS_CHANGE>\nThe user changed setting `Model Selection` from None to Gemini 4 Hydrogen (Medium)\n</USER_SETTINGS_CHANGE>",
        }),
        json.dumps({
            "step_index": 1,
            "type": "PLANNER_RESPONSE",
            "created_at": "2026-12-09T01:00:01Z",
            "model": "gemini-4-hydrogen-medium",
            "thinking": "先看文件内容",
            "tool_calls": [
                {
                    "name": "view_file",
                    "args": {
                        "AbsolutePath": '"/tmp/hello.txt"',
                        "toolAction": '"Reading hello.txt"',
                        "toolSummary": '"Read hello.txt"',
                    },
                }
            ],
        }),
        json.dumps({
            "step_index": 2,
            "type": "GENERIC",
            "status": "DONE",
            "created_at": "2026-12-09T01:00:02Z",
            "content": "Created At: 2026-12-09\nCompleted At: 2026-12-09\nhello world",
        }),
    ]
    pending: dict[str, dict[str, Any]] = {}
    settings: dict[str, Any] = {}
    items = parse_agy_chunk(("\n".join(lines) + "\n").encode("utf-8"), pending, settings=settings)

    assert settings["model"] == "gemini-4-hydrogen-medium"
    assert items[0]["kind"] == "user" and items[0]["text"] == "读一下 hello.txt"
    assert items[1]["kind"] == "thinking"
    t = items[2]["tool"]
    assert t["name"] == "Read"
    assert t["summary"] == "Reading hello.txt"
    assert t["input"]["AbsolutePath"] == "/tmp/hello.txt"
    assert "toolAction" not in t["input"]
    assert t["result"] == "hello world"
    assert t["done"] is True and t["is_error"] is False


def test_codex_idle_prompt_accepts_rotating_placeholders() -> None:
    assert _is_idle_prompt_ready("  › Ask Codex to do anything\n")
    assert _is_idle_prompt_ready("  › Explain this codebase\n")
    assert _is_idle_prompt_ready("  › \n")
    assert not _is_idle_prompt_ready("  › half typed user draft\n")
    assert not _is_idle_prompt_ready("Select Model  esc back\n  › Ask Codex to do anything\n")


def test_model_catalog_probe_source_compiles() -> None:
    ns: dict[str, Any] = {}
    exec(PROBE_SOURCE, ns)
    assert callable(ns["probe_catalog"])

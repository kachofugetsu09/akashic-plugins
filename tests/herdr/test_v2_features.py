r"""Herdr v2 增强能力单元测试：尾优先分页读取、高危命令审批锁、$/\/ 命令发现、Diff/Subagent 富化与全文检索片段。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from plugins.herdr.adapters import (
    compute_diff_stats,
    discover_commands,
    enrich_items_for_ui,
    search_transcript_snippet,
)
from plugins.herdr.blocked import _annotate_prompt_safety, classify_visible_screen, parse_blocked_screen, raw_fallback_prompt
from plugins.herdr.client import LocalHerdrClient, MachineConfig


def test_read_file_tail_and_older_pagination(tmp_path: Path) -> None:
    transcript = tmp_path / "session.jsonl"
    # 生成约 45KB JSONL，确保超过 16KB 最小窗口，可完整测试尾页与向上翻页
    lines = [json.dumps({"idx": i, "text": f"message-{i}-" + "x" * 160}) for i in range(240)]
    transcript.write_text("\n".join(lines) + "\n", encoding="utf-8")

    client = LocalHerdrClient(MachineConfig(id="local", label="本机", transport="local"))
    tail = asyncio.run(client.read_file_tail(str(transcript), before_offset=-1, max_bytes=16 * 1024))
    assert tail["exists"] is True
    assert tail["end_offset"] == transcript.stat().st_size
    assert tail["start_offset"] > 0
    assert tail["has_older"] is True
    tail_rows = [json.loads(line) for line in tail["data"].decode("utf-8").splitlines() if line.strip()]
    assert tail_rows[-1]["idx"] == 239
    assert tail_rows[0]["idx"] > 0

    older = asyncio.run(client.read_file_tail(str(transcript), before_offset=tail["start_offset"], max_bytes=16 * 1024))
    assert older["end_offset"] == tail["start_offset"]
    assert older["start_offset"] < tail["start_offset"]
    older_rows = [json.loads(line) for line in older["data"].decode("utf-8").splitlines() if line.strip()]
    assert older_rows[-1]["idx"] == tail_rows[0]["idx"] - 1


def test_dangerous_command_locks_allow_always() -> None:
    prompt = {
        "kind": "choice",
        "question": "Run command?",
        "context": "rm -rf /tmp/something",
        "options": [
            {"number": 1, "label": "Yes, allow once", "selected": True, "checked": None},
            {"number": 2, "label": "Yes, always allow for this session", "selected": False, "checked": None},
            {"number": 3, "label": "No, type something else", "selected": False, "checked": None},
        ],
        "hints": "",
        "cursor": 0,
    }
    annotated = _annotate_prompt_safety(prompt)
    assert annotated["dangerous"] is True
    assert annotated["danger_reason"]
    opts = annotated["options"]
    assert opts[0]["blocked_by_danger"] is False
    assert opts[1]["is_always"] is True
    assert opts[1]["blocked_by_danger"] is True
    assert opts[2]["allows_text"] is True


def test_discover_commands_codex_and_agy(tmp_path: Path) -> None:
    skill_dir = tmp_path / ".agents" / "skills" / "demo-skill"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text("---\nname: demo-skill\ndescription: 示例技能\n---\nbody\n", encoding="utf-8")

    wf_dir = tmp_path / ".agents" / "workflows"
    wf_dir.mkdir(parents=True)
    (wf_dir / "ship.md").write_text("---\ndescription: 发布检查流程\n---\nstep 1\n", encoding="utf-8")

    codex_cmds = discover_commands("codex", str(tmp_path), kind="all")
    assert any(c["sigil"] == "$" and c["name"] == "demo-skill" for c in codex_cmds)
    assert any(c["sigil"] == "/" and c["name"] == "compact" for c in codex_cmds)

    agy_cmds = discover_commands("agy", str(tmp_path), kind="all")
    assert any(c["sigil"] == "/" and c["name"] == "ship" for c in agy_cmds)
    assert any(c["sigil"] == "$" and c["name"] == "demo-skill" for c in agy_cmds)


def test_enrich_items_diff_stats_and_subagent_task_summary() -> None:
    diff_text = "--- a/calc.py\n+++ b/calc.py\n@@ -1,2 +1,3 @@\n def add(a, b):\n-    return a\n+    return a + b\n+    # fixed\n"
    added, removed = compute_diff_stats(diff_text)
    assert added == 2
    assert removed == 1

    items = [
        {
            "id": "t1",
            "kind": "tool",
            "tool": {
                "id": "call_1",
                "name": "apply_patch",
                "summary": "calc.py",
                "diff": diff_text,
                "done": True,
            },
        },
        {
            "id": "t2",
            "kind": "tool",
            "tool": {
                "id": "call_2",
                "name": "invoke_subagent",
                "summary": "Codebase Researcher",
                "input": {"Role": "Codebase Researcher", "Prompt": "inspect auth"},
                "result": "Found token refresh in auth.py",
                "done": True,
            },
        },
    ]
    enriched = enrich_items_for_ui(items)
    assert enriched[0]["tool"]["diff_stats"]["added"] == 2
    assert "calc.py" in enriched[0]["tool"]["diff_stats"]["files"]
    assert enriched[1]["tool"]["task_summary"]["kind"] == "task"
    assert enriched[1]["tool"]["task_summary"]["title"] == "Codebase Researcher"
    assert enriched[1]["tool"]["task_summary"]["state"]["tone"] == "done"


def test_search_transcript_snippet(tmp_path: Path) -> None:
    transcript = tmp_path / "chat.jsonl"
    transcript.write_text(
        json.dumps({"role": "assistant", "content": "We fixed the zero-jump prism transition cleanly."}) + "\n",
        encoding="utf-8",
    )
    snippet = search_transcript_snippet(transcript, "zero-jump")
    assert snippet is not None
    assert "zero-jump" in snippet


def test_classify_visible_screen_prevents_false_blocked_approval() -> None:
    codex_working_screen = (
        "• 北京市气象台今早 6 点的预报显示，白天最高也低于冰点，夜里还会更冷。\n"
        "  ‣ Called akashic.render_visual\n\n"
        "• Working (43s • esc to interrupt)\n"
        "  └ Tip: Press ^t to open the full transcript.\n\n"
        "› Ask Codex to do anything\n\n"
        "  GPT-6.2-Sol low · ~ · 给我可视化 今天的北京天气\n"
        "  ← for agents                 ⚠ 1 warning · f2 to view\n"
    )
    assert parse_blocked_screen(codex_working_screen) is None
    assert classify_visible_screen(codex_working_screen) == "working"

    codex_idle_screen = (
        "• 已渲染北京天气交互卡片。\n\n"
        "› Ask Codex to do anything\n\n"
        "  GPT-6.2-Sol low · ~ · 给我可视化 今天的北京天气\n"
        "  ← for agents                 ⚠ 1 warning · f2 to view\n"
    )
    assert parse_blocked_screen(codex_idle_screen) is None
    assert classify_visible_screen(codex_idle_screen) == "idle"

    unknown_modal = "Unexpected interactive prompt\nPress Enter to continue"
    assert parse_blocked_screen(unknown_modal) is None
    assert classify_visible_screen(unknown_modal) == "unknown"
    raw = raw_fallback_prompt(unknown_modal)
    assert raw["kind"] == "raw" and len(raw["fingerprint"]) == 16

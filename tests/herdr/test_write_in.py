"""不同终端的自填交互不能共用一次盲按回车。"""
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from plugins.herdr.blocked import agy_write_in_ready, build_answer_steps, parse_blocked_screen
from plugins.herdr.protocol import HerdrError
from plugins.herdr.service import HerdrService


QUESTION = "Question 1/1: Pick a fruit?\n  1. Another fruit\n  2. Custom colors\n> 3. Write-in...\n\n"
MENU = QUESTION + "  ↑/↓ Navigate · enter Write-in · esc Skip"
EDIT = QUESTION + "  Your answer:\n\n\n  enter Submit · esc Back\nesc to cancel"


def test_only_send_text_to_empty_matching_write_in() -> None:
    prompt = parse_blocked_screen(MENU)
    assert prompt
    assert [o["allows_text"] for o in prompt["options"]] == [False, False, True]
    for number in (1, 2):
        with pytest.raises(ValueError, match="不接收文本"):
            build_answer_steps(prompt, option=number, text="Mango")
    with pytest.raises(ValueError, match="非空文本"):
        build_answer_steps(prompt, option=3)
    assert agy_write_in_ready(EDIT, prompt)
    assert not agy_write_in_ready(EDIT.replace("Your answer:", "Your answer:\n  My draft"), prompt)
    assert not agy_write_in_ready(EDIT.replace("fruit?", "color?"), prompt)
    assert not agy_write_in_ready(EDIT.replace("Another fruit", "Pear"), prompt)
    editing = parse_blocked_screen(EDIT)
    assert editing
    with pytest.raises(ValueError, match="正在编辑"):
        build_answer_steps(editing, option=3, text="Mango")


def test_claude_edits_inline_and_missing_cursor_cannot_default_to_first_row() -> None:
    prompt = parse_blocked_screen("Which license?\n❯ 1. MIT\n  2. Apache\n  3. Type something.\nEnter to select")
    assert prompt
    steps = build_answer_steps(prompt, option=3, text="ISC")
    assert [s.get("keys") or s.get("text") for s in steps] == [["down", "down"], "ISC", ["enter"]]
    with pytest.raises(ValueError, match="光标"):
        build_answer_steps({**prompt, "cursor": None}, option=1)
    with pytest.raises(ValueError, match="不接收文本"):
        build_answer_steps({"kind": "confirm"}, option=1, text="no")


@pytest.mark.asyncio
async def test_stop_after_enter_if_terminal_did_not_open_the_editor(tmp_path: Path) -> None:
    service = HerdrService(tmp_path)
    client = Mock(machine=service.registry.get("local"))
    client.call = AsyncMock(side_effect=[{"read": {"text": MENU}}, {}, {"read": {"text": "Allow? (y/n)"}}])
    service._clients["local"] = client
    with pytest.raises(HerdrError) as err:
        await service.answer_blocked("local", "p", text="Mango")
    assert err.value.code == "stale_prompt"
    assert [call.args[0] for call in client.call.await_args_list] == ["pane.read", "pane.send_keys", "pane.read"]

"""审批按钮与当前屏幕中的命令和选项绑定。"""
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from plugins.herdr.blocked import parse_blocked_screen
from plugins.herdr.protocol import HerdrError
from plugins.herdr.service import HerdrService


def test_checked_choices_change_the_question_but_cursor_does_not() -> None:
    question = "Pick colors?\n> 1. [ ] Red\n  2. [ ] Blue\n↑/↓ Navigate · space Toggle · enter Submit"
    initial = parse_blocked_screen(question)
    moved = parse_blocked_screen(question.replace("> 1.", "  1.").replace("  2.", "> 2."))
    checked = parse_blocked_screen(question.replace("[ ] Blue", "[x] Blue"))
    assert initial and moved and checked
    assert initial["fingerprint"] == moved["fingerprint"] != checked["fingerprint"]


@pytest.mark.asyncio
async def test_changed_command_and_locked_choice_send_no_keys(tmp_path: Path) -> None:
    svc = HerdrService(tmp_path)
    first = "Review command\nls example\nRun command?\n> 1. Allow once\n  2. Always allow\n  3. Cancel"
    second = first.replace("ls example", "rm -rf example")
    client = Mock(machine=svc.registry.get("local"), call=AsyncMock(return_value={"read": {"text": second}}))
    svc._clients["local"] = client
    original = parse_blocked_screen(first)
    current = parse_blocked_screen(second)
    assert original and current
    with pytest.raises(HerdrError) as stale:
        await svc.answer_blocked("local", "p", option=1, expected_fingerprint=original["fingerprint"])
    assert stale.value.code == "stale_prompt"
    with pytest.raises(HerdrError) as locked:
        await svc.answer_blocked("local", "p", option=2, expected_fingerprint=current["fingerprint"])
    assert locked.value.code == "bad_answer"
    assert [request.args[0] for request in client.call.await_args_list] == ["pane.read", "pane.read"]

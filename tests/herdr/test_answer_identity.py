"""审批按钮与当前屏幕中的命令和选项绑定。"""
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from plugins.herdr.blocked import detect_missed_blocker, has_empty_composer, parse_blocked_screen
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


_PANEL = (
    " ┃ helper needs approval for Bash\n ┃ ────────\n ┃\n ┃ ● Bash(ls example)\n"
    " ┃ ctrl+k approve · alt+j manage\n────────\n>\n────────\n? for shortcuts"
)


def test_agy_panel_requires_a_command_and_a_frame_above_the_last_composer() -> None:
    assert not has_empty_composer("agy", _PANEL)
    assert parse_blocked_screen(_PANEL.replace(" ┃ ● Bash(ls example)", "")) is None
    assert parse_blocked_screen(_PANEL.replace("manage\n", "manage\nquoted text\n")) is None
    assert parse_blocked_screen(_PANEL + "\n────────\n>\n────────") is None
    assert parse_blocked_screen("<hc>\n" + _PANEL + "\n</hc>") is None


@pytest.mark.asyncio
async def test_agy_subagent_approval_is_bound_to_one_command(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    svc = HerdrService(tmp_path)
    client = Mock(machine=svc.registry.get("local"), call=AsyncMock(return_value={"read": {"text": _PANEL}}))
    svc._clients["local"] = client
    monkeypatch.setattr(svc, "refresh_machine", AsyncMock())
    prompt = detect_missed_blocker(_PANEL)
    assert prompt and prompt["context"] == "● Bash(ls example)" and prompt["cursor"] == -1
    for fingerprint in ("", "stale"):
        with pytest.raises(HerdrError):
            await svc.answer_blocked("local", "p", option=1, expected_fingerprint=fingerprint)
    with pytest.raises(HerdrError):
        await svc.answer_blocked("local", "p", cancel=True, expected_fingerprint=prompt["fingerprint"])
    for option in (2, 1):
        await svc.answer_blocked("local", "p", option=option, expected_fingerprint=prompt["fingerprint"])
    sent = [req.args[1]["keys"] for req in client.call.await_args_list if req.args[0] == "pane.send_keys"]
    assert sent == [["alt+j"], ["ctrl+k"]]

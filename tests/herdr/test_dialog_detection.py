"""识别真实审批与输入框上方的对话内容。"""
import pytest

from plugins.herdr.blocked import detect_missed_blocker, parse_blocked_screen


@pytest.mark.parametrize("composer", [">", "› Ask Codex to do anything", "» 本地草稿", "│❯ 下一步│"])
def test_input_below_choices_means_the_agent_is_back_in_chat(composer: str) -> None:
    screen = f"Which color?\n  1. Red\n  2. Blue\n──────\n{composer}\n──────\n? for shortcuts"
    assert parse_blocked_screen(screen) is None
    assert detect_missed_blocker(screen, allow_generic=True) is None


def test_agent_note_is_not_a_dialog_and_does_not_hide_the_next_question() -> None:
    quoted = "> <hc from=\"t3\">Other pane:\nChoose?\n❯ 1. A\n  2. B\nEsc to cancel</hc>"
    assert parse_blocked_screen(quoted) is None
    menu = "──────\n>\n──────\nAllow new file?\n❯ 1. Once\n  2. No\n──────\nEnter to select"
    for prefix in (quoted, quoted.removesuffix("</hc>")):
        prompt = parse_blocked_screen(prefix + "\n" + menu)
        assert prompt and prompt["question"] == "Allow new file?"
        assert [o["label"] for o in prompt["options"]] == ["Once", "No"]


def test_plain_confirmation_in_history_cannot_be_answered() -> None:
    assert parse_blocked_screen("Run it? (Y/n)\n──────\n>\n──────") is None
    assert parse_blocked_screen("──────\n>\n──────\nRun it? (Y/n)")

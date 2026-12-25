"""按终端实际显示的勾选结果提交多选题。"""
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from plugins.herdr.blocked import multiselect_keys, parse_blocked_screen
from plugins.herdr.protocol import HerdrError
from plugins.herdr.service import HerdrService


AGY = (
    "Question 1/1: Pick colors?\n  1. [x] Red\n> 2. [ ] Blue\n  3. [ ] Green\n  4. Write-in...\n"
    "↑/↓ Navigate · space Toggle · enter Submit · esc Skip"
)


def test_agy_changes_only_the_difference_and_avoids_write_in() -> None:
    prompt = parse_blocked_screen(AGY)
    assert prompt
    keys, _, cursor = multiselect_keys(prompt, [3, 1])
    assert keys == ["down", "space"] and cursor == 2
    assert multiselect_keys(prompt, [1])[0] == []
    for invalid in [[], [3, 3], [4], [0], [5]]:
        with pytest.raises(ValueError):
            multiselect_keys(prompt, invalid)
    no_cursor = parse_blocked_screen(AGY.replace("> 2.", "  2."))
    assert no_cursor
    with pytest.raises(ValueError, match="光标"):
        multiselect_keys(no_cursor, [1, 3])


@pytest.mark.parametrize("close", ["Submit", "Next"])
def test_claude_closing_row_is_not_a_checkbox(close: str) -> None:
    screen = f"Pick colors?\n  1. [ ] Red\n❯ 2. [✔] Blue\n  3. [ ] Type something\n  {close}"
    prompt = parse_blocked_screen(screen)
    assert prompt and prompt["multi_select"] and prompt["submit"] == close
    keys, expected, cursor = multiselect_keys(prompt, [1])
    assert keys == ["up", "enter", "down", "enter", "down", "down"]
    result = parse_blocked_screen(f"Pick colors?\n  1. [✔] Red\n  2. [ ] Blue\n  3. [ ] Type something\n❯ {close}")
    assert result and result["cursor"] == cursor == 3 and result["fingerprint"] == expected
    with pytest.raises(ValueError):
        multiselect_keys(prompt, [3])


@pytest.mark.asyncio
async def test_never_submit_after_unexpected_screen_change(tmp_path: Path) -> None:
    svc = HerdrService(tmp_path)
    client = Mock(machine=svc.registry.get("local"))
    client.call = AsyncMock(side_effect=[{"read": {"text": AGY}}, {}, {"read": {"text": "Allow access? (y/n)"}}])
    svc._clients["local"] = client
    prompt = parse_blocked_screen(AGY)
    assert prompt
    with pytest.raises(HerdrError) as fail:
        await svc.answer_blocked("local", "p", options=[1, 3], expected_fingerprint=prompt["fingerprint"])
    assert fail.value.code == "stale_prompt"
    assert [c.args[1]["keys"] for c in client.call.await_args_list if c.args[0] == "pane.send_keys"] == [["down", "space"]]

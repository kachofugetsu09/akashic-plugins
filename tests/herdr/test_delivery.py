"""运行中投递的具名 Herdr RPC 和 CLI 屏幕交互。"""
from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from plugins.herdr.delivery import WorkingDelivery, composer_holds
from plugins.herdr.protocol import HerdrError


def box(agent: str, content: str = "", rows: str = "") -> str:
    if agent == "codex":
        return f"• Working (6s • esc to interrupt)\n{rows}\n› {content}\n\n  tab to queue message"
    marker = "❯" if agent == "claude" else ">"
    footer = "Press up to edit queued messages     accept-edits" if rows else "esc to cancel"
    return f"Running…\n{rows}\n────────────\n{marker} {content}\n────────────\n {footer}"


class Terminal:
    def __init__(self, agent: str, *screens: str) -> None:
        self.agent = {"name": "lab", "terminal_id": "term", "agent": agent, "pane_id": "p", "agent_status": "working"}
        self.screens = list(screens)
        self.sent: list[str | list[str]] = []
        self.delivery = WorkingDelivery(Mock(call=self.rpc), {**self.agent, "agent_name": "lab"})

    async def rpc(self, method: str, params: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        if method == "pane.read":
            assert params == {"pane_id": "p", "source": "visible", "format": "ansi"}
            return {"read": {"text": self.screens.pop(0) if len(self.screens) > 1 else self.screens[0]}}
        assert params["target"] == "lab"
        if method == "agent.get":
            return {"agent": self.agent}
        assert method in {"agent.prompt", "agent.send_keys"} and "wait" not in params
        self.sent.append(params["text"] if method == "agent.prompt" else params["keys"])
        return {}


@pytest.fixture(autouse=True)
def instant(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("plugins.herdr.delivery._SETTLE", 0)
    monkeypatch.setattr("plugins.herdr.delivery._RECHECK", 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("agent", ["codex", "claude", "agy"])
@pytest.mark.parametrize("mode", ["steer", "queue"])
async def test_native_delivery(agent: str, mode: str) -> None:
    row = {
        "codex": "• Queued follow-up inputs\n  ↳ 补 充" if mode == "queue" else "• Messages to be submitted after next tool call",
        "claude": "❯ 补 充",
        "agy": "▸ 补 充 (alt+m to send immediately)",
    }[agent]
    empty, queued = box(agent), box(agent, rows=row)
    terminal = Terminal(agent, empty, queued, queued, empty)
    register = Mock()
    result = await terminal.delivery.send("补 充", mode, register)
    register.assert_called_once_with()
    assert result["delivery"] == mode
    if agent == "codex" and mode == "queue":
        assert terminal.sent == [[*"\x1b[200~", "补", "space", "充", *"\x1b[201~", "tab"]]
    elif mode == "queue" or agent == "codex":
        assert terminal.sent == ["补 充"]
    else:
        assert terminal.sent == ["补 充", ["alt+m"] if agent == "agy" else ["ctrl+x", "ctrl+s"]]


@pytest.mark.asyncio
@pytest.mark.parametrize("agent", ["agy", "codex", "claude"])
async def test_never_submit_user_draft_or_menu(agent: str) -> None:
    for screen in [box(agent, "my draft"), box(agent, "\nsecond line"), "Allow? (y/n)", "sh-5.2$ ", ""]:
        terminal = Terminal(agent, screen)
        register = Mock()
        with pytest.raises(HerdrError) as error:
            await terminal.delivery.send("test", "steer", register)
        assert error.value.code in {"input_in_use", "agent_blocked"}
        assert not terminal.sent
        register.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["/model", "!echo hello", "x\x1b[201~", "x\renter", "x\x03"])
async def test_block_special_inputs(text: str) -> None:
    terminal = Terminal("codex", box("codex"))
    with pytest.raises(HerdrError, match="普通消息"):
        await terminal.delivery.send(text, "queue", None)
    assert not terminal.sent


@pytest.mark.asyncio
@pytest.mark.parametrize("agent", ["codex", "claude", "agy"])
async def test_long_paste_only_represses_submit_for_our_input(agent: str) -> None:
    text = "这是一行较长的文字\n" * 150
    held = box(agent, f"[Pasted Content {len(text)} chars]" if agent == "codex" else "[Pasted text #1 +150 lines]")
    terminal = Terminal(agent, box(agent), held, held, box(agent))
    await terminal.delivery.send(text, "steer", None)
    assert terminal.sent == [text, ["enter"]]
    assert not composer_holds(agent, box(agent, text + "additional text"), text)
    assert not composer_holds(agent, box(agent, rows="❯ hello"), "hello")


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["queue", "steer"])
async def test_stuck_paste_is_bounded_and_never_replayed(mode: str) -> None:
    terminal = Terminal("codex", box("codex"), box("codex", "修正\n标题"))
    with pytest.raises(HerdrError) as error:
        await terminal.delivery.send("修正标题", mode, None)
    assert error.value.code == "not_submitted"
    assert terminal.sent[1:] == [["tab" if mode == "queue" else "enter"]] * 2


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["draft", "approval", "replaced", "exit", "shell", "blocked", "offline"])
async def test_changed_target_before_retry_stops_input(change: str) -> None:
    next_screen = {"draft": box("codex", "mine"), "approval": "Allow? (y/n)"}.get(change, box("codex", "abc"))
    terminal = Terminal("codex", box("codex"), box("codex", "abc"), next_screen)

    async def change_target(method: str, params: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        if len(terminal.screens) == 1 and method == "agent.get":
            if change == "offline":
                raise HerdrError("offline", "lost")
            terminal.agent.update({
                "replaced": {"terminal_id": "replaced"}, "exit": {"exited": True},
                "shell": {"agent": ""}, "blocked": {"agent_status": "blocked"},
            }.get(change, {}))
        return await terminal.rpc(method, params, **kwargs)

    terminal.delivery.client.call = AsyncMock(side_effect=change_target)
    with pytest.raises(HerdrError):
        await terminal.delivery.send("abc", "steer", None)
    assert terminal.sent == ["abc"]


@pytest.mark.asyncio
@pytest.mark.parametrize("agent,rows", [
    ("agy", "▸ add"), ("agy", "▸ add (ctrl+c to send immediately)"),
    ("agy", "▸ other\n▸ add (alt+m to send immediately)"),
    ("agy", "▸ unrelated (alt+m to send immediately)"),
    ("claude", "❯ other\n❯ add"), ("claude", "❯ unrelated"),
])
async def test_no_send_now_on_ambiguous_queue(agent: str, rows: str) -> None:
    terminal = Terminal(agent, box(agent), box(agent, rows=rows))
    result = await terminal.delivery.send("add", "steer", None)
    assert result["delivery"] == "queue" and result["notice"]
    assert terminal.sent == ["add"]


@pytest.mark.asyncio
async def test_draft_appears_before_alt_m() -> None:
    row = "▸ add (alt+m to send immediately)"
    terminal = Terminal("agy", box("agy"), box("agy", rows=row), box("agy", "other draft", row))
    assert (await terminal.delivery.send("add", "steer", None))["delivery"] == "queue"
    assert terminal.sent == ["add"]


@pytest.mark.asyncio
@pytest.mark.parametrize("agent,row,key", [
    ("claude", "❯ first line\n second line", ["ctrl+x", "ctrl+s"]),
    ("agy", "▸ first line... (alt+m to send immediately)", ["alt+m"]),
])
async def test_send_now_rechecks_wrapped_or_truncated_queue(agent: str, row: str, key: list[str]) -> None:
    queued = box(agent, rows=row)
    terminal = Terminal(agent, box(agent), queued, queued, box(agent))
    text = "first line\nsecond line"
    assert (await terminal.delivery.send(text, "steer", None))["delivery"] == "steer"
    assert terminal.sent == [text, key]


@pytest.mark.asyncio
async def test_send_now_key_ignored_does_not_claim_steer_or_repeat_it() -> None:
    queued = box("agy", rows="▸ fix it (alt+m to send immediately)")
    terminal = Terminal("agy", box("agy"), queued)
    result = await terminal.delivery.send("fix it", "steer", None)
    assert result["delivery"] == "queue" and result["notice"]
    assert terminal.sent == ["fix it", ["alt+m"]]

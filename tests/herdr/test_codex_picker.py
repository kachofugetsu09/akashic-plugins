"""逐屏回放 Codex 0.180 的会话内模型菜单。"""
from __future__ import annotations

from typing import Any

import pytest

from plugins.herdr.codex_model import switch_model
from plugins.herdr.protocol import HerdrError


@pytest.mark.asyncio
@pytest.mark.parametrize(("footer", "key"), [
    ("enter session · esc back", "enter"),
    ("enter default · s session · esc back", "s"),
])
async def test_select_persistent_only_with_explicit_session_key(footer: str, key: str) -> None:
    screens = iter([
        "» \x1b[2mAsk Codex to do anything\x1b[0m\n─────",
        "› /model  GPT-6.1 Sol · choose model and reasoning\n  effort\n─────\n» /model",
        "Select Model and Effort\n› 1. GPT-6.3 Astra  Description\nenter select · esc back",
        "Select Reasoning Level for GPT-6.3 Astra\n› 1. Medium (default)\n  2. Persistent\n" + footer,
        "Select Reasoning Level for GPT-6.3 Astra\n  1. Medium (default)\n› 2. Persistent\n" + footer,
        "• Model changed to gpt-6.3-astra persistent for this\nsession only\n› Ask Codex to do anything",
    ])
    sent: list[str] = []

    async def call(method: str, args: dict[str, Any], **_: Any) -> dict[str, Any]:
        if method == "pane.read":
            return {"read": {"text": next(screens)}}
        sent.extend(args["keys"])
        return {}

    actual = await switch_model(call, "p", "gpt-6.3-astra", "GPT-6.3-Astra", "persistent")
    assert actual == "persistent"
    assert sent == [*"/model", "enter", "enter", "down", key]


@pytest.mark.asyncio
async def test_default_only_menu_closes_without_switching_or_sending_a_prompt() -> None:
    ready = "› \x1b[2mExplain this codebase\x1b[0m\n─────"
    screens = iter([
        ready, "› /model  choose what model to use\n› /model",
        "Select Model and Effort\n› 1. GPT-6.1 Sol (current)\nenter select · esc back",
        "Select Reasoning Level for GPT-6.1 Sol\n› 1. Low (default) (current)\nenter default · esc back",
        "Select Reasoning Level for GPT-6.1 Sol\nenter default · esc back", ready,
    ])
    sent: list[str] = []

    async def call(method: str, args: dict[str, Any], **_: Any) -> dict[str, Any]:
        if method == "pane.read":
            return {"read": {"text": next(screens)}}
        sent.extend(args["keys"])
        return {}

    with pytest.raises(HerdrError, match="仅对本会话"):
        await switch_model(call, "p", "gpt-6.1-sol", "GPT-6.1-Sol", "low")
    assert sent == [*"/model", "enter", "enter", "esc"]


@pytest.mark.asyncio
async def test_placeholder_text_entered_by_user_is_a_draft() -> None:
    async def call(method: str, _: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        assert method == "pane.read"
        return {"read": {"text": "› Explain this codebase\n─────"}}

    with pytest.raises(HerdrError, match="草稿"):
        await switch_model(call, "p", "sol", "Sol", "high")

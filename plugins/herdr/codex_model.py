"""Use the Codex TUI's session-only action on an existing interactive pane."""
from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable
from typing import Any

from .protocol import HerdrError

Call = Callable[..., Awaitable[dict[str, Any]]]
_ROW = re.compile(r"^\s*(›)?\s*(\d+)\.\s+(.*?)\s*$")
_EFFORT = {"none": "None", "minimal": "Minimal", "low": "Low", "medium": "Medium", "high": "High", "xhigh": "Extra high", "max": "Max", "ultra": "Ultra"}


def _fail(message: str) -> HerdrError:
    return HerdrError("model_switch_unavailable", message)


def _row_name(text: str) -> str:
    return re.split(r"\s{2,}", text, maxsplit=1)[0].removesuffix(" (current)").removesuffix(" (default)").casefold()


async def switch_model(call: Call, pane_id: str, model: str, label: str, effort: str) -> str:
    """Drive the visible picker by verified labels, never absolute menu positions."""
    async def screen() -> str:
        result = await call("pane.read", {"pane_id": pane_id, "source": "visible", "format": "text"}, timeout=2.0)
        return str((result.get("read") or {}).get("text") or "")

    async def keys(*values: str) -> None:
        await call("pane.send_keys", {"pane_id": pane_id, "keys": list(values)}, timeout=2.0)

    async def wait_for(predicate: Callable[[str], bool], message: str) -> str:
        for _ in range(16):
            current = await screen()
            if predicate(current):
                return current
            await asyncio.sleep(0.10)
        raise _fail(message)

    async def select(current: str, header: str, name: str) -> str:
        # The picker scrolls at small pane heights. Follow the selection marker,
        # checking the menu on every step; wrap by scanning the other direction.
        seen: set[int] = set()
        direction = "down"
        for _ in range(64):
            if header not in current or "esc back" not in current:
                break
            selected = next((m for line in current.splitlines() if (m := _ROW.match(line)) and m[1]), None)
            if selected is None:
                break
            if _row_name(selected[3]) == name.casefold():
                return current
            index = int(selected[2])
            if index in seen:
                if direction == "up":
                    break
                direction = "up"
                seen.clear()
            seen.add(index)
            await keys(direction)
            await asyncio.sleep(0.06)
            current = await screen()
        raise _fail(f"Codex 菜单没有可确认的选项：{name}；未发送消息")

    before = await screen()
    if not re.search(r"(?m)^\s*›\s+Ask Codex to do anything\s*$", before) or "esc back" in before:
        raise _fail("Codex 输入框不是空闲空白状态；未触碰终端草稿")
    # Individual keys cause Codex to open its slash-command completions; a
    # bracketed paste followed by Enter is not equivalent in the TUI.
    await keys(*"/model")
    await wait_for(lambda text: "/model" in text and "choose what model" in text, "无法确认 Codex 斜杠菜单；未提交命令")
    await keys("enter")
    menu = await wait_for(lambda text: "Select Model" in text and "esc back" in text, "Codex 没有打开可识别的模型菜单")
    applied = False
    try:
        if "Select Model and Effort" not in menu:
            await select(menu, "Select Model", "All models")
            await keys("enter")
            menu = await wait_for(lambda text: "Select Model and Effort" in text, "无法读取 Codex 完整模型菜单")
        await select(menu, "Select Model and Effort", label)
        await keys("enter")
        header = f"Select Reasoning Level for {label}"
        menu = await wait_for(lambda text: header in text and "esc back" in text, "无法确认 Codex 推理强度菜单")
        if effort in {"max", "ultra"}:
            await select(menu, header, "More reasoning…")
            await keys("enter")
            header = "Advanced Reasoning"
            menu = await wait_for(lambda text: header in text and "esc back" in text, "无法确认 Codex 高级推理菜单")
        if effort:
            menu = await select(menu, header, _EFFORT[effort])
        if "s session" not in menu:
            raise _fail("此 Codex 版本没有确认仅对当前会话生效的入口")
        confirmation = re.compile(rf"Model changed to {re.escape(model)} (\S+) for this session only")
        await keys("s")
        applied = True
        after = await wait_for(
            lambda text: len(confirmation.findall(" ".join(text.split()))) > len(confirmation.findall(" ".join(before.split())))
            or ("esc back" not in text and re.search(rf"(?m)^\s*{re.escape(label)}\s+\S+\s+·", text) is not None),
            "Codex 未确认当前会话的新模型；请检查窗格后再试",
        )
        match = re.search(rf"(?m)^\s*{re.escape(label)}\s+(\S+)\s+·", after)
        if match is None or (effort and match[1] != effort):
            raise _fail("Codex 未确认请求的推理强度")
        return match[1]
    finally:
        if not applied:
            current = await screen()
            if "esc back" in current and any(h in current for h in ("Select Model", "Select Reasoning Level", "Advanced Reasoning")):
                await keys("esc")

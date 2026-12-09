"""Use the Codex TUI's session-only action on an existing interactive pane."""
from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable
from typing import Any

from .protocol import HerdrError

Call = Callable[..., Awaitable[dict[str, Any]]]
_ROW = re.compile(r"^\s*(›)?\s*(\d+)\.\s+(.*?)\s*$")
_EFFORT = {
    "none": "None",
    "minimal": "Minimal",
    "low": "Low",
    "medium": "Medium",
    "high": "High",
    "xhigh": "Extra high",
    "max": "Max",
    "ultra": "Ultra",
}
_IDLE_PLACEHOLDER_HINTS = (
    "ask codex",
    "explain ",
    "find and fix",
    "summarize ",
    "improve ",
    "write tests",
    "implement ",
    "refactor ",
    "review ",
    "debug ",
)


def _fail(message: str) -> HerdrError:
    return HerdrError("model_switch_unavailable", message)


def _row_name(text: str) -> str:
    return re.split(r"\s{2,}", text, maxsplit=1)[0].removesuffix(" (current)").removesuffix(" (default)").casefold()


def _is_idle_prompt_ready(screen_text: str) -> bool:
    if "esc back" in screen_text or "esc to interrupt" in screen_text.lower():
        return False
    for line in reversed(screen_text.splitlines()):
        m = re.match(r"^\s*›(?:\s+(.*))?$", line)
        if not m:
            continue
        rest = (m.group(1) or "").strip()
        if not rest:
            return True
        low = rest.lower()
        if any(low.startswith(h) for h in _IDLE_PLACEHOLDER_HINTS):
            return True
        return False
    return False


async def switch_model(call: Call, pane_id: str, model: str, label: str, effort: str) -> str:
    """Drive the visible picker by verified labels, never absolute menu positions."""
    async def screen() -> str:
        result = await call("pane.read", {"pane_id": pane_id, "source": "visible", "format": "text"}, timeout=2.0)
        return str((result.get("read") or {}).get("text") or "")

    async def keys(*values: str) -> None:
        await call("pane.send_keys", {"pane_id": pane_id, "keys": list(values)}, timeout=2.0)

    async def wait_for(predicate: Callable[[str], bool], message: str, attempts: int = 20) -> str:
        for _ in range(attempts):
            current = await screen()
            if predicate(current):
                return current
            await asyncio.sleep(0.10)
        raise _fail(message)

    async def select(current: str, header: str, name: str) -> str:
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
    if not _is_idle_prompt_ready(before):
        raise _fail("Codex 输入框不是空闲空白状态；未触碰终端草稿")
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
        confirmation = re.compile(rf"Model changed to {re.escape(model)}(?:\s+(\S+))?\s+for this session only", re.I)
        before_hits = len(confirmation.findall(" ".join(before.split())))
        await keys("s")
        applied = True
        after = await wait_for(
            lambda text: len(confirmation.findall(" ".join(text.split()))) > before_hits
            or ("esc back" not in text and re.search(rf"(?mi)^\s*{re.escape(label)}\s+\S+\s+·", text) is not None),
            "Codex 未确认当前会话的新模型；请检查窗格后再试",
        )
        # Prefer explicit confirmation line (safe even when narrow panes truncate the footer).
        conf_matches = confirmation.findall(" ".join(after.split()))
        if len(conf_matches) > before_hits:
            confirmed_eff = str(conf_matches[-1] or "").strip().lower()
            if effort and confirmed_eff and confirmed_eff != effort.lower():
                raise _fail(f"Codex 确认的推理强度为 {confirmed_eff}，与请求的 {effort} 不一致")
            return confirmed_eff or effort
        match = re.search(rf"(?mi)^\s*{re.escape(label)}\s+(\S+)\s+·", after)
        if match is None or (effort and match[1].lower() != effort.lower()):
            raise _fail("Codex 未确认请求的推理强度")
        return match[1].lower()
    finally:
        if not applied:
            for _ in range(3):
                current = await screen()
                if "esc back" in current and any(h in current for h in ("Select Model", "Select Reasoning Level", "Advanced Reasoning")):
                    await keys("esc")
                    await asyncio.sleep(0.08)
                else:
                    break

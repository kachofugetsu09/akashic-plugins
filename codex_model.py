"""Use the Codex TUI's session-only action on an existing interactive pane."""
from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable
from typing import Any

from .blocked import has_empty_composer, strip_ansi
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
    "persistent": "Persistent",
}


def _fail(message: str) -> HerdrError:
    return HerdrError("model_switch_unavailable", message)


def _row_name(text: str) -> str:
    return re.split(r"\s{2,}", text, maxsplit=1)[0].removesuffix(" (current)").removesuffix(" (default)").casefold()


def _label(name: str) -> str:
    # GPT-6.1-Sol 在目录里用短横，在终端里写成 GPT-6.1 Sol。
    return re.sub(r"[-\s]+", " ", name.casefold()).strip()


def _model_command(text: str) -> bool:
    """只有输入框和内置命令提示同时匹配，才可以提交 /model。"""
    lines = [line.strip() for line in text.splitlines() if line.strip().startswith(("›", "»"))]
    if len(lines) < 2 or lines[-1] not in ("› /model", "» /model") or not lines[-2].startswith("› /model "):
        return False
    menu = " ".join(text[text.rfind(lines[-2]):].split()).casefold()
    return bool(re.match(r"› /model (?:[^›]{0,80} · )?choose (?:what model|model and reasoning)", menu))


def _session_key(menu: str) -> str:
    """旧版与跨模型选择用 s，同模型的新菜单用 Enter。禁止回车覆盖默认值。"""
    footer = next((line for line in reversed(menu.splitlines()) if "esc back" in line), "")
    if re.search(r"\bs session\b", footer):
        return "s"
    if re.search(r"\benter session\b", footer):
        return "enter"
    raise _fail("无法确认仅对本会话生效的按键，已取消切换")


async def switch_model(call: Call, pane_id: str, model: str, label: str, effort: str) -> str:
    """根据终端当前菜单的名称与按键切换模型，只作用于当前会话。"""
    async def screen(fmt: str = "text") -> str:
        result = await call("pane.read", {"pane_id": pane_id, "source": "visible", "format": fmt}, timeout=2.0)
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
            if _label(_row_name(selected[3])) == _label(name):
                return current
            index = int(selected[2])
            target = next((
                int(m[2]) for line in current.splitlines()
                if (m := _ROW.match(line)) and _label(_row_name(m[3])) == _label(name)
            ), None)
            if target is not None:
                direction = "down" if target > index else "up"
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

    # 1. 占位文案与用户键入的同名草稿只有样式不同。
    raw = await screen("ansi")
    before = strip_ansi(raw)
    if not has_empty_composer("codex", raw) or "esc to interrupt" in before.casefold():
        raise _fail("输入框忙碌或已有草稿，未发送按键")
    applied = False
    try:
        await keys(*"/model")
        await wait_for(_model_command, "无法确认 Codex 的 /model 菜单，未提交命令")
        await keys("enter")
        menu = await wait_for(lambda text: "Select Model" in text and "esc back" in text, "未找到 Codex 的模型菜单")

        # 2. 按当前菜单真实显示的标签定位，避免依赖选项顺序。
        if "Select Model and Effort" not in menu:
            await select(menu, "Select Model", "All models")
            await keys("enter")
            menu = await wait_for(lambda text: "Select Model and Effort" in text, "无法读取 Codex 完整模型菜单")
        menu = await select(menu, "Select Model and Effort", label)
        selected = next(m for line in menu.splitlines() if (m := _ROW.match(line)) and m[1])
        display = re.split(r"\s{2,}", selected[3], maxsplit=1)[0].removesuffix(" (current)").removesuffix(" (default)")
        await keys("enter")
        header = f"Select Reasoning Level for {display}"
        menu = await wait_for(lambda text: header in text and "esc back" in text, "无法确认 Codex 推理强度菜单")
        if effort in {"max", "ultra"}:
            await select(menu, header, "More reasoning…")
            await keys("enter")
            header = "Advanced Reasoning"
            menu = await wait_for(lambda text: header in text and "esc back" in text, "无法确认 Codex 高级推理菜单")
        if effort:
            menu = await select(menu, header, _EFFORT[effort])
        # 3. 只走会话级确认。新旧版的默认快捷键含义相反。
        confirm_key = _session_key(menu)
        confirmation = re.compile(rf"Model changed to {re.escape(model)}(?:\s+(\S+))?\s+for this session only", re.I)
        before_hits = confirmation.findall(" ".join(before.split()))

        def confirmed(text: str) -> bool:
            if "esc back" in text:
                return False
            hits = confirmation.findall(" ".join(text.split()))
            return bool(hits and hits != before_hits and (not effort or hits[-1].casefold() == effort))

        footer = re.compile(rf"(?mi)^\s*{re.escape(display)}\s+(\S+)(?:\s+(?:fast|ultrafast))?\s+·")
        await keys(confirm_key)
        applied = True
        after = await wait_for(
            lambda text: confirmed(text)
            or ("esc back" not in text and (m := footer.search(text)) is not None and (not effort or m[1].lower() == effort)),
            "Codex 未确认当前会话的新模型，请检查窗格后再试",
            attempts=45,
        )
        # 窄窗格的页脚可能被截断，优先采用 Codex 的明确回执。
        conf_matches = confirmation.findall(" ".join(after.split()))
        if confirmed(after):
            confirmed_eff = str(conf_matches[-1] or "").strip().lower()
            if effort and confirmed_eff and confirmed_eff != effort.lower():
                raise _fail(f"Codex 确认的推理强度为 {confirmed_eff}，与请求的 {effort} 不一致")
            return confirmed_eff or effort
        match = footer.search(after)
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
                    prompts = [line.strip() for line in current.splitlines() if line.strip().startswith(("›", "»"))]
                    if prompts and prompts[-1] in ("› /model", "» /model"):
                        await keys("ctrl+u")
                    break

"""向运行中的 CLI 投递消息。只操作具名 Agent，不向窗格粘贴或清除草稿。"""
from __future__ import annotations

import asyncio
import re
from collections.abc import Callable
from typing import Any, Literal

from .blocked import _is_codex_composer_footer, has_empty_composer, is_startup_waiting_screen, parse_blocked_screen, strip_ansi
from .client import LocalHerdrClient
from .protocol import HerdrError
from .remote_bridge import RemoteHerdrClient

BusyMode = Literal["reject", "queue", "steer"]
_MARKERS = {"agy": ">", "claude": "❯", "codex": "›»"}
_RULE = re.compile(r"[─━═]{3,}")
_QUEUE_HINT = "Press up to edit queued messages"
_AGY_KEY = " (alt+m to send immediately)"
_SETTLE = 0.45  # Herdr 的 agent.prompt 先返回，在粘贴约 300 ms 后才发 Enter。
_RECHECK = 0.35


def _compact(text: str) -> str:
    return "".join(text.split())


def _composer(agent: str, screen: str) -> tuple[list[str], str]:
    """只取最后的输入区，保留其上方紧邻的排队行。历史消息不能证明粘贴滞留。"""
    lines = [line.strip() for line in strip_ansi(screen).splitlines()]
    for i in reversed(range(len(lines))):
        if not lines[i] or lines[i][0] not in _MARKERS[agent]:
            continue
        before = lines[:i]
        if before and _RULE.fullmatch(before[-1]):
            before.pop()
        box = [lines[i][1:].strip()]
        for j in range(i + 1, len(lines)):
            row = lines[j]
            if _RULE.fullmatch(row) or (agent == "codex" and not row and _is_codex_composer_footer(lines[j:])):
                break
            box.append(row)
        return before, "\n".join(box).strip()
    return [], ""


def composer_holds(agent: str, screen: str, text: str) -> bool:
    """补按提交键前要求全文匹配或匹配本次长粘贴的折叠标记，不接受前缀相同的草稿。"""
    if has_empty_composer(agent, screen) or parse_blocked_screen(screen):
        return False
    _, box = _composer(agent, screen)
    if not box:
        return False
    if _compact(box) == _compact(text):
        return True
    if agent == "codex":
        return box == f"[Pasted Content {len(text)} chars]"
    folded = re.fullmatch(r"\[Pasted text #\d+ \+(\d+) lines?\]", box)
    return bool(folded and "\n" in text and int(folded[1]) in (text.count("\n"), text.count("\n") + 1))


def _send_now_keys(agent: str, screen: str, text: str) -> list[str]:
    """立即发送会带上整个队列。只允许单条可辨认的消息，拒绝发送草稿或他人的排队项。"""
    if not has_empty_composer(agent, screen):
        return []
    before, _ = _composer(agent, screen)
    rows = [row for row in before if row]
    if not rows:
        return []
    last = rows.pop()
    if agent == "agy":
        if not strip_ansi(screen).strip().splitlines()[-1].strip().startswith(_QUEUE_HINT):
            return []
        if not last.startswith("▸ ") or not last.endswith(_AGY_KEY) or (rows and rows[-1].startswith("▸ ")):
            return []
        preview = last[2:-len(_AGY_KEY)].strip()
        prefix = preview.removesuffix("...").removesuffix("…")
        if preview == text.strip() or (prefix != preview and len(prefix) >= 8 and text.strip().startswith(prefix)):
            return ["alt+m"]
    if agent == "claude":
        # Claude 可能把一条队列消息折成多行。若上面还有队列项，快捷键会一起发送。
        while rows and not last.startswith("❯ ") and len(last) < len(text) + 2:
            last = rows.pop() + last
        if last.startswith("❯ ") and _compact(last[2:]) == _compact(text) and not (rows and rows[-1].startswith("❯ ")):
            return ["ctrl+x", "ctrl+s"]
    return []


def _codex_queue_keys(text: str) -> list[str]:
    # agent.prompt 固定用 Enter。通过同一次具名 RPC 发送 bracketed paste 和 Tab。
    # 字符逐个编码，避免正文中的 "enter" 等被解析为逻辑按键。
    special = {" ": "space", "\n": "enter", "\t": "tab"}
    return [*"\x1b[200~", *(special.get(c, c) for c in text), *"\x1b[201~", "tab"]


class WorkingDelivery:
    def __init__(self, client: LocalHerdrClient | RemoteHerdrClient, pane: dict[str, Any]) -> None:
        self.client = client
        self.pid = pane["pane_id"]
        self.name = pane["agent_name"]
        self.agent = pane["agent"]
        self.terminal = pane["terminal_id"]

    async def _screen(self, *, checking: bool = False) -> str:
        """每次输入前重新绑定目标，尤其是在采样监听游标、等待粘贴或换题之后。"""
        current = (await self.client.call("agent.get", {"target": self.name}, timeout=4))["agent"]
        if (
            current.get("exited") or current.get("pane_id") != self.pid or current.get("terminal_id") != self.terminal
            or current.get("name") != self.name or current.get("agent") != self.agent
        ):
            raise HerdrError("pane_changed", "目标 Agent 已退出或被替换，已停止输入")
        if current.get("agent_status") == "blocked":
            raise HerdrError("agent_blocked", "请先用 herdr_answer 处理审批，已停止输入")
        finished = checking and current.get("agent_status") in ("idle", "done")
        if current.get("launch_pending") or current.get("interactive_ready") is False or (
            not finished and current.get("agent_status") != "working"
        ):
            raise HerdrError("not_ready", "Agent 已不在工作中或仍在启动，已停止输入")
        read = await self.client.call("pane.read", {"pane_id": self.pid, "source": "visible", "format": "ansi"}, timeout=4)
        screen = str(read["read"]["text"])
        if parse_blocked_screen(screen):
            raise HerdrError("agent_blocked", "请先用 herdr_answer 处理审批，已停止输入")
        if is_startup_waiting_screen(screen):
            raise HerdrError("not_ready", "Agent 仍在启动，已停止输入")
        if finished and not has_empty_composer(self.agent, screen):
            raise HerdrError("delivery_unknown", "工作已结束且输入框非空，未补按提交键，请用 herdr_read 核对")
        return screen

    async def _press(self, keys: list[str]) -> None:
        await self.client.call("agent.send_keys", {"target": self.name, "keys": keys}, timeout=5)

    async def _submitted(self, text: str, key: str) -> str:
        # 正文只发一次。先给 CLI 时间消化长粘贴，确认仍是本条消息才补按原提交键。
        for attempt in range(3):
            await asyncio.sleep(_SETTLE)
            screen = await self._screen(checking=True)
            if has_empty_composer(self.agent, screen):
                return screen
            if not composer_holds(self.agent, screen, text):
                break
            if attempt == 2:
                raise HerdrError("not_submitted", "消息仍滞留在输入框，请用 herdr_read 核对，不要重复粘贴")
            await asyncio.sleep(_RECHECK)
            screen = await self._screen(checking=True)
            if has_empty_composer(self.agent, screen):
                return screen
            if not composer_holds(self.agent, screen, text):
                break
            await self._press([key])
        raise HerdrError("delivery_unknown", "无法确认输入框是否已提交，请用 herdr_read 核对，勿重复发送")

    async def send(self, text: str, mode: Literal["queue", "steer"], register: Callable[[], None] | None) -> dict[str, str]:
        if self.agent not in _MARKERS or not self.name or not self.terminal:
            raise HerdrError("unsupported_agent", "运行中只能向身份明确的 Codex、Claude Code 或 Agy 发送")
        text = text.replace("\r\n", "\n")
        if not text.strip() or re.search(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]", text) or re.match(r"\s*(?:!|/[\w:-]+(?:\s|$))", text):
            raise HerdrError("bad_request", "运行中只接受普通消息，不能发送控制字符、斜杠或 shell 命令")
        before = await self._screen()
        if not has_empty_composer(self.agent, before):
            raise HerdrError("input_in_use", "无法确认输入框为空，已保留草稿。请用 herdr_read(mode='screen') 查看")
        if register:
            register()
        tab = self.agent == "codex" and mode == "queue"
        if tab:
            await self._press(_codex_queue_keys(text))
        else:
            await self.client.call("agent.prompt", {"target": self.name, "text": text}, timeout=10)
        after = await self._submitted(text, "tab" if tab else "enter")
        if mode == "queue":
            return {"delivery": "queue"}
        if self.agent == "codex":
            if "Messages to be submitted at end of turn" not in strip_ansi(after):
                return {"delivery": "steer"}
        else:
            keys = _send_now_keys(self.agent, after, text)
            if keys and _QUEUE_HINT not in strip_ansi(before) and not _send_now_keys(self.agent, before, text):
                latest = await self._screen()
                if _send_now_keys(self.agent, latest, text) == keys:
                    await self._press(keys)
                    await asyncio.sleep(_SETTLE)
                    final = await self._screen(checking=True)
                    if has_empty_composer(self.agent, final) and not _send_now_keys(self.agent, final, text):
                        return {"delivery": "steer"}
        return {"delivery": "queue", "notice": "已提交到队列，未能确认立即插话。请勿重发。"}

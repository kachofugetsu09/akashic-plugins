"""Claude 的设置与会话摘要。与单文件远端桥共用，只依赖标准库。"""
import json
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, BinaryIO

CLAUDE_PERMISSIONS = {
    "ask": "default",
    "default": "default",
    "accept_edits": "accept_edits",
    "accept-edits": "accept_edits",
    "acceptedits": "accept_edits",
    "plan": "plan",
    "auto": "auto",
    "dontask": "dont_ask",
    "dont_ask": "dont_ask",
    "dont-ask": "dont_ask",
    "bypass": "bypass",
    "bypasspermissions": "bypass",
    "bypass_permissions": "bypass",
    "dangerously-skip-permissions": "bypass",
}


def claude_settings(record: dict[str, Any]) -> dict[str, str]:
    """主会话的权限可以单独变化，错误占位消息不代表模型切换。"""
    values: dict[str, str] = {}
    mode = record.get("permissionMode")
    if isinstance(mode, str) and (permission := CLAUDE_PERMISSIONS.get(mode.strip().lower())):
        values["permission"] = permission
    message = record.get("message")
    if record.get("type") == "assistant" and isinstance(message, dict):
        model = message.get("model")
        if isinstance(model, str) and model.strip() and model.strip() != "<synthetic>":
            values["model"] = model.strip()
    return values


def _claude_first_text(content: object) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list) or any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
        return ""
    return " ".join(str(b.get("text") or "") for b in content if isinstance(b, dict) and b.get("type") == "text")


def claude_record(line: bytes) -> dict[str, Any]:
    """跳过残缺行、内部记录和旁支消息。"""
    try:
        row = json.loads(line.decode("utf-8", errors="replace"))
    except json.JSONDecodeError:
        return {}
    return row if isinstance(row, dict) and not row.get("isSidechain") and not row.get("isMeta") else {}


def _tail_blocks(stream: BinaryIO) -> Iterator[list[bytes]]:
    """从末尾按块倒读最多 4 MiB。只拼接跨块的完整事件。"""
    start = stream.tell()
    end = stream.seek(0, 2)
    floor = max(start, end - 4 * 1024 * 1024)
    carry = b""
    while end > floor:
        offset = max(floor, end - 128 * 1024)
        stream.seek(offset)
        lines = (stream.read(end - offset) + carry).split(b"\n")
        carry = lines.pop(0) if offset > start else b""
        end = offset
        yield lines


def read_claude_meta(path: Path, clean_title: Callable[[str], str]) -> tuple[str, str, str, dict[str, str]]:
    """保留原生标题、摘要和首个有效问题，向前补齐最新的主会话设置。"""
    custom = summary = first = ""
    settings: dict[str, str] = {}
    with path.open("rb") as stream:
        # 1. 先读首部，找到标题后无需遍历整份历史。
        while stream.tell() < (128 * 1024 if first else 8 * 1024 * 1024):
            line = stream.readline(8 * 1024 * 1024)
            if not line:
                break
            if not any(key in line for key in (b'"message"', b'"custom-title"', b'"summary"', b'"permissionMode"')):
                continue
            row = claude_record(line)
            settings.update(claude_settings(row))
            kind = row.get("type")
            if kind == "custom-title" and isinstance(row.get("customTitle"), str):
                custom = row["customTitle"].strip()
            elif kind == "summary" and isinstance(row.get("summary"), str) and not summary:
                summary = row["summary"].strip()
            elif kind == "user" and not first and isinstance(row.get("message"), dict):
                first = clean_title(_claude_first_text(row["message"].get("content")))

        # 2. 权限与模型独立变化，最新一次有效的记录为准。
        latest: dict[str, str] = {}
        title_found = False
        for block in _tail_blocks(stream):
            for line in reversed(block):
                if not any(key in line for key in (b'"permissionMode"', b'"model"', b'"custom-title"')):
                    continue
                row = claude_record(line)
                if not title_found and row.get("type") == "custom-title" and isinstance(row.get("customTitle"), str):
                    custom = row["customTitle"].strip()
                    title_found = True
                for key, value in claude_settings(row).items():
                    latest.setdefault(key, value)
            if "permission" in latest and "model" in latest:
                break
        settings.update(latest)
    return custom, summary, first, settings

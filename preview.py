"""在日志所在的机器筛出可能的提问，展示语义仍由原转写解析器决定。"""

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any, BinaryIO, cast


def _preview_lines(stream: BinaryIO, end: int) -> Iterator[bytes]:
    """从预览快照的位置按块倒读，保留跨块记录，舍弃预算边界处的半行。"""
    floor = max(0, end - 16 * 1024 * 1024)
    parts: list[bytes] = []
    while end > floor:
        start = max(floor, end - 256 * 1024)
        _ = stream.seek(start)
        data = stream.read(end - start)
        if len(data) != end - start:
            raise OSError("预览期间会话记录已变化")
        end = start
        lines = data.split(b"\n")
        if len(lines) == 1:
            parts.append(data)
            continue
        lines[-1] += b"".join(reversed(parts))
        parts = [lines[0]]
        yield from reversed(lines[1:])
    if not floor:
        yield b"".join(reversed(parts))


def _preview_row(line: bytes) -> dict[str, Any]:
    try:
        row = json.loads(line)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return {}
    return cast(dict[str, Any], row) if isinstance(row, dict) else {}


def _preview_message(line: bytes, agent: str) -> bytes:
    """只传可能含人类输入的消息，去掉同一行中的图片数据和工具输出。"""
    if b'"user"' not in line and b'"queued_command"' not in line:
        return b""
    row = _preview_row(line)
    field = "content"
    if agent == "codex":
        if row.get("type") != "response_item" or not isinstance(row.get("payload"), dict):
            return b""
        message: dict[str, Any] = row["payload"]
        if message.get("type") != "message" or message.get("role") != "user":
            return b""
    elif row.get("type") == "attachment" and b'"queued_command"' in line and isinstance(row.get("attachment"), dict):
        message = row["attachment"]
        field = "prompt"
    else:
        if row.get("type") != "user" or not isinstance(row.get("message"), dict):
            return b""
        message = row["message"]
        _ = row.pop("toolUseResult", None)
    if isinstance(message.get(field), list):
        parts: list[Any] = message[field]
        kept: list[dict[str, Any]] = []
        for part in parts:
            if not isinstance(part, dict):
                continue
            block = cast(dict[str, Any], part)
            kind = block.get("type")
            if kind in ("text", "input_text", "output_text"):
                kept.append(block)
            elif kind == "image":
                kept.append({"type": kind})
            elif kind == "input_image":
                kept.append({"type": kind, "image_url": ""})
        if not kept:
            return b""
        message[field] = kept
    return json.dumps(row, ensure_ascii=False, separators=(",", ":")).encode(errors="backslashreplace")


def read_task_inputs(path: str, agent: str, end: int) -> bytes:
    """只传回最近的候选输入，避免经 SSH 搬运整轮工具输出。"""
    inputs: list[bytes] = []
    remaining = 256 * 1024
    step: int | None = None
    with Path(path).open("rb") as stream:
        for line in _preview_lines(stream, end):
            # 1. 只筛记录类型。系统提示、队列、通知仍交给同一份解析器判别。
            if agent in ("codex", "claude"):
                line = _preview_message(line, agent)
                if not line:
                    continue
            elif agent == "agy":
                # 回退可以由非输入事件触发，必须检查中间的每个步骤。
                row = _preview_row(line)
                current = row.get("step_index")
                if type(current) is not int or (step is not None and current >= step):
                    continue
                step = current
                if row.get("type") != "USER_INPUT":
                    continue
            else:
                break
            # 2. 不能跳过放不下的新问题，再把旧问题当成当前任务。
            remaining -= len(line) + 1
            if remaining < 0:
                break
            inputs.append(line)
            if len(inputs) == 16:
                break
    return b"\n".join(reversed(inputs))

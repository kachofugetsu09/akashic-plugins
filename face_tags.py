"""QQ 表情标签解码、纯文本 Markdown 退化与消息分段。

1:1 转译自 Memoh qq/face_tags.go 与 channel.StripInlineMarkup。
"""

from __future__ import annotations

import base64
import json
import re

_FACE_TAG_RE = re.compile(r'<faceType=\d+,faceId="[^"]*",ext="([^"]*)">')
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\(([^)]+)\)")
_MD_IMAGE_RE = re.compile(r"!\[([^\]]*)\]\(([^)]+)\)")
_MD_BOLD_RE = re.compile(r"\*\*(.+?)\*\*|__(.+?)__")
_MD_STRIKE_RE = re.compile(r"~~(.+?)~~")
_MD_HEADING_RE = re.compile(r"^#{1,6}\s+", re.MULTILINE)


def decode_face_tag(raw: str) -> str | None:
    """解码单条 QQ 表情标签为中文描述。"""
    match = _FACE_TAG_RE.search(raw)
    if match is None:
        return None
    try:
        decoded = base64.b64decode(match.group(1))
        payload = json.loads(decoded.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    text = payload.get("text")
    if isinstance(text, str) and text.strip():
        return text.strip()
    return None


def parse_face_tags(text: str) -> str:
    """将消息中的 QQ <faceType=...> 标签替换为【表情: ...】。"""
    if not text.strip():
        return ""

    def _replace(match: re.Match[str]) -> str:
        decoded = decode_face_tag(match.group(0))
        return f"【表情: {decoded}】" if decoded else match.group(0)

    return _FACE_TAG_RE.sub(_replace, text)


def strip_inline_markup(text: str) -> str:
    """当机器人未开通 QQ Markdown 权限（或频道目标）时，将 Markdown 退化为清晰纯文本。"""
    result = _MD_IMAGE_RE.sub(lambda m: m.group(1) or m.group(2), text)
    result = _MD_LINK_RE.sub(lambda m: f"{m.group(1)} ({m.group(2)})", result)
    result = _MD_HEADING_RE.sub("", result)
    result = _MD_BOLD_RE.sub(lambda m: m.group(1) or m.group(2) or "", result)
    result = _MD_STRIKE_RE.sub(r"\1", result)
    return result


def split_text(text: str, limit: int = 2000) -> list[str]:
    """按 QQ 单条消息字符上限（默认 2000）切分文本。"""
    cleaned = text.strip()
    if not cleaned:
        return []
    if len(cleaned) <= limit:
        return [cleaned]
    chunks: list[str] = []
    remaining = cleaned
    while remaining:
        if len(remaining) <= limit:
            chunks.append(remaining)
            break
        cut = remaining.rfind("\n\n", 0, limit + 1)
        if cut < limit // 2:
            cut = remaining.rfind("\n", 0, limit + 1)
        if cut < limit // 2:
            cut = limit
        piece = remaining[:cut].strip()
        if piece:
            chunks.append(piece)
        remaining = remaining[cut:].lstrip("\n")
    return chunks

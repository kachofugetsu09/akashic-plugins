"""微信出站 Markdown 过滤器与分段器。

1:1 转译自 Memoh weixin/markdown_filter.go（源自 @tencent-weixin/openclaw-weixin 2.4.9）。
保留代码块、行内代码、表格、分隔线、粗体（**）及非 CJK 斜体；
剥离微信渲染异常的 CJK 斜体/粗斜体标记、H5/H6 标题前缀，并移除内联图片语法 ![alt](url)。
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import IntEnum


class _InlineKind(IntEnum):
    IMAGE = 0
    BOLD3 = 1
    ITALIC = 2
    UBOLD3 = 3
    UITALIC = 4


_INLINE_MARKERS: dict[_InlineKind, str] = {
    _InlineKind.IMAGE: "![",
    _InlineKind.BOLD3: "***",
    _InlineKind.ITALIC: "*",
    _InlineKind.UBOLD3: "___",
    _InlineKind.UITALIC: "_",
}


@dataclass
class _InlineState:
    kind: _InlineKind
    acc: str = ""


def _contains_cjk(text: str) -> bool:
    for ch in text:
        code = ord(ch)
        if (
            0x4E00 <= code <= 0x9FFF
            or 0x3400 <= code <= 0x4DBF
            or 0x3000 <= code <= 0x303F
            or 0x3040 <= code <= 0x30FF
            or 0xAC00 <= code <= 0xD7AF
            or 0xFF00 <= code <= 0xFFEF
        ):
            return True
    return False


class StreamingMarkdownFilter:
    """字符级状态机，按微信客户端渲染能力过滤 Markdown 语法。"""

    def __init__(self) -> None:
        self._buf = ""
        self._fence = False
        self._sol = True
        self._inl: _InlineState | None = None

    def feed(self, delta: str) -> str:
        self._buf += delta
        return self._pump(eof=False)

    def flush(self) -> str:
        return self._pump(eof=True)

    def _pump(self, *, eof: bool) -> str:
        out: list[str] = []
        while self._buf:
            state = (len(self._buf), self._sol, self._fence, self._inl)
            if self._fence:
                out.append(self._pump_fence(eof))
            elif self._inl is not None:
                out.append(self._pump_inline())
            elif self._sol:
                out.append(self._pump_sol(eof))
            else:
                out.append(self._pump_body(eof))
            if (len(self._buf), self._sol, self._fence, self._inl) == state:
                break
        if eof and self._inl is not None:
            out.append(_INLINE_MARKERS[self._inl.kind] + self._inl.acc)
            self._inl = None
        return "".join(out)

    def _pump_fence(self, eof: bool) -> str:
        if self._sol:
            if len(self._buf) < 3 and not eof:
                return ""
            if self._buf.startswith("```"):
                nl = self._buf.find("\n", 3)
                if nl != -1:
                    self._fence = False
                    line = self._buf[: nl + 1]
                    self._buf = self._buf[nl + 1 :]
                    self._sol = True
                    return line
                if eof:
                    self._fence = False
                    line = self._buf
                    self._buf = ""
                    return line
                return ""
            self._sol = False
        nl = self._buf.find("\n")
        if nl != -1:
            chunk = self._buf[: nl + 1]
            self._buf = self._buf[nl + 1 :]
            self._sol = True
            return chunk
        chunk = self._buf
        self._buf = ""
        return chunk

    def _pump_sol(self, eof: bool) -> str:
        b = self._buf
        first = b[0]
        if first == "\n":
            self._buf = b[1:]
            return "\n"
        if first == "`":
            if len(b) < 3 and not eof:
                return ""
            if b.startswith("```"):
                nl = b.find("\n", 3)
                if nl != -1:
                    self._fence = True
                    line = b[: nl + 1]
                    self._buf = b[nl + 1 :]
                    self._sol = True
                    return line
                if eof:
                    self._buf = ""
                    return b
                return ""
            self._sol = False
            return ""
        if first == ">":
            self._sol = False
            return ""
        if first == "#":
            n = 0
            while n < len(b) and b[n] == "#":
                n += 1
            if n == len(b) and not eof:
                return ""
            if 5 <= n <= 6 and n < len(b) and b[n] == " ":
                self._buf = b[n + 1 :]
                self._sol = False
                return ""
            self._sol = False
            return ""
        if first in {" ", "\t"}:
            if not b.lstrip(" \t") and not eof:
                return ""
            self._sol = False
            return ""
        if first in {"-", "*", "_"}:
            j = 0
            while j < len(b) and (b[j] == first or b[j] == " "):
                j += 1
            if j == len(b) and not eof:
                return ""
            if j == len(b) or b[j] == "\n":
                if b[:j].count(first) >= 3:
                    if j < len(b):
                        self._buf = b[j + 1 :]
                        self._sol = True
                        return b[: j + 1]
                    self._buf = ""
                    return b
            self._sol = False
            return ""
        self._sol = False
        return ""

    def _pump_body(self, eof: bool) -> str:
        b = self._buf
        i = 0
        length = len(b)
        while i < length:
            c = b[i]
            if c == "\n":
                out = b[: i + 1]
                self._buf = b[i + 1 :]
                self._sol = True
                return out
            if c == "!" and i + 1 < length and b[i + 1] == "[":
                out = b[:i]
                self._buf = b[i + 2 :]
                self._inl = _InlineState(kind=_InlineKind.IMAGE)
                return out
            if c in {"*", "_"}:
                kind3 = _InlineKind.BOLD3 if c == "*" else _InlineKind.UBOLD3
                kind1 = _InlineKind.ITALIC if c == "*" else _InlineKind.UITALIC
                if i + 2 < length and b[i + 1] == c and b[i + 2] == c:
                    out = b[:i]
                    self._buf = b[i + 3 :]
                    self._inl = _InlineState(kind=kind3)
                    return out
                if i + 1 < length and b[i + 1] == c:
                    i += 2
                    continue
                if i + 1 < length and b[i + 1] not in {" ", "\n"}:
                    out = b[:i]
                    self._buf = b[i + 1 :]
                    self._inl = _InlineState(kind=kind1)
                    return out
            i += 1
        hold = 0
        if not eof:
            if b.endswith(("**", "__")):
                hold = 2
            elif b.endswith(("*", "_", "!")):
                hold = 1
        out = b[: length - hold]
        self._buf = b[length - hold :]
        return out

    def _pump_inline(self) -> str:
        inl = self._inl
        assert inl is not None
        inl.acc += self._buf
        self._buf = ""

        if inl.kind in {_InlineKind.BOLD3, _InlineKind.UBOLD3}:
            marker = _INLINE_MARKERS[inl.kind]
            idx = inl.acc.find(marker)
            if idx == -1:
                return ""
            content = inl.acc[:idx]
            self._buf = inl.acc[idx + 3 :]
            self._inl = None
            if _contains_cjk(content):
                return content
            return f"{marker}{content}{marker}"

        if inl.kind in {_InlineKind.ITALIC, _InlineKind.UITALIC}:
            marker = _INLINE_MARKERS[inl.kind]
            j = 0
            while j < len(inl.acc):
                if inl.acc[j] == "\n":
                    result = marker + inl.acc[: j + 1]
                    self._buf = inl.acc[j + 1 :]
                    self._inl = None
                    self._sol = True
                    return result
                if inl.acc[j] == marker:
                    if j + 1 < len(inl.acc) and inl.acc[j + 1] == marker:
                        j += 2
                        continue
                    content = inl.acc[:j]
                    self._buf = inl.acc[j + 1 :]
                    self._inl = None
                    if _contains_cjk(content):
                        return content
                    return f"{marker}{content}{marker}"
                j += 1
            return ""

        # _InlineKind.IMAGE: ![alt](url)
        cb = inl.acc.find("]")
        if cb == -1:
            nl = inl.acc.find("\n")
            if nl != -1:
                result = "![" + inl.acc[: nl + 1]
                self._buf = inl.acc[nl + 1 :]
                self._inl = None
                self._sol = True
                return result
            return ""
        if cb + 1 >= len(inl.acc):
            return ""
        if inl.acc[cb + 1] != "(":
            result = "![" + inl.acc[: cb + 1]
            self._buf = inl.acc[cb + 1 :]
            self._inl = None
            return result
        cp = inl.acc.find(")", cb + 2)
        if cp == -1:
            nl = inl.acc.find("\n", cb + 2)
            if nl != -1:
                result = "![" + inl.acc[: nl + 1]
                self._buf = inl.acc[nl + 1 :]
                self._inl = None
                self._sol = True
                return result
            return ""
        # 完整 ![alt](url) 直接移除
        self._buf = inl.acc[cp + 1 :]
        self._inl = None
        return ""


def filter_markdown(text: str) -> str:
    """将通用 Markdown 过滤为微信可正常显示的文本。"""
    f = StreamingMarkdownFilter()
    return f.feed(text) + f.flush()


def split_text(text: str, limit: int = 4000) -> list[str]:
    """按字符上限分段，优先在段落或换行处切分。"""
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

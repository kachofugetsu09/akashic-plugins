"""会话内正文查找：按会话和查找范围建立的内存索引，按 seq 增量追加。

首建要解析整段消息体（生产主会话 2 万条约 5 秒），所以建好后存一份到库旁的索引目录：
重启后直接加载再追加新消息。它是可随时删除的派生数据，前缀版本不符时整份重建。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sqlite3
import threading
from bisect import bisect_right
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path

from markdown_it import MarkdownIt

from plugins.ledger.contract import TextHit, TextSearch

_logger = logging.getLogger(__name__)

# 最近查找过的会话常驻；最大的生产会话（1.1 万条消息）正文约 155 万字，索引连原文约 6MB。
_CACHED_SESSIONS = 4
_SNIPPET_BEFORE = 32
_SNIPPET_AFTER = 80
_SEPARATOR = "\x00"
_FILE_VERSION = 2
# 增量追加积累到这么多条才重写索引文件；没写进去的部分下次加载后再追加，代价很小。
_SAVE_AFTER_ENTRIES = 50

# 只取输入与回复里的 text 段：消息体里其余部分（上下文材料、历史记录、工具结果）不在聊天正文里显示。
_TEXT_ROWS = (
    "SELECT m.seq, m.id, m.ts, json_extract(m.body,'$.kind') AS kind, json_extract(p.value,'$.value') AS text, NULL "
    "FROM messages m, json_each(m.body,'$.parts') p "
    "WHERE m.session_key=? AND m.seq>? AND m.seq<=? AND instr(m.body,'\"kind\":\"text\"')>0 "
    "AND json_extract(m.body,'$.kind') IN ('input','output') AND json_extract(p.value,'$.kind')='text' "
    "ORDER BY m.seq, p.key"
)


# 只索引工具行明确显示的说明。工具参数、回执和隐藏材料不进入这个索引或磁盘缓存。
_TOOL_ROWS = (
    "SELECT m.seq, m.id, m.ts, 'tool', json_extract(p.value, '$.arguments.description'), p.key "
    "FROM messages m, json_each(m.body,'$.parts') p "
    "WHERE m.session_key=? AND m.seq>? AND m.seq<=? AND instr(m.body,'\"description\"')>0 "
    "AND json_extract(m.body,'$.kind')='output' AND json_extract(p.value,'$.kind')='tool_call' "
    "ORDER BY m.seq, p.key"
)
_MARKDOWN = MarkdownIt("commonmark", {"html": False}).enable(["table", "strikethrough"])


def _visible(text: str) -> str:
    """拼接行内可见文字，保留代码、转义字符和跨段边界。"""
    if not re.search(r"[*_~`\\&\[<>#]", text):
        return text
    blocks: list[str] = []
    for block in _MARKDOWN.parse(text):
        if block.type in ("fence", "code_block"):
            blocks.append(block.content.rstrip("\n"))
        elif block.children:
            blocks.append("".join(
                "\n" if token.type in ("softbreak", "hardbreak") else token.content
                for token in block.children if token.type not in ("image", "html_inline")
            ))
    return "\n".join(blocks)


@dataclass(slots=True)
class _Entry:
    seq: int
    message_id: str
    kind: str
    timestamp: str
    text: str
    part_index: int | None = None


@dataclass(slots=True)
class _SessionText:
    revision: int | None
    through: int = -1
    entries: list[_Entry] = field(default_factory=list)
    # 小写正文首尾相接成一个字符串，starts[i] 是第 i 条消息在其中的起点；查找只做 C 层 str.find。
    starts: list[int] = field(default_factory=list)
    haystack: str = ""
    lock: threading.Lock = field(default_factory=threading.Lock)
    loaded: bool = False
    saved_entries: int = -1

    # 追加 (through, head] 区间里的正文；消息只追加，前缀改写由 revision 失效整份索引。
    def extend(self, connection: sqlite3.Connection, session_id: str, head: int, tools: bool) -> None:
        if head <= self.through:
            return
        pending: list[_Entry] = []
        sql = _TOOL_ROWS if tools else _TEXT_ROWS
        for seq, message_id, ts, kind, text, part in connection.execute(sql, (session_id, self.through, head)):
            if not isinstance(text, str) or not text:
                continue
            if not tools and pending and pending[-1].seq == seq:
                pending[-1].text += "\n" + text
            else:
                pending.append(_Entry(seq, message_id, kind, ts, text, part))
        entries = []
        for item in pending:
            visible = item.text if tools else _visible(item.text)
            if visible == item.text:
                entries.append(item)
            else:
                entries.append(_Entry(item.seq, item.message_id, item.kind, item.timestamp, visible))
                entries.append(_Entry(item.seq, item.message_id, "source", item.timestamp, item.text))
        self._append(entries)
        self.through = head

    def _append(self, pending: list[_Entry]) -> None:
        chunks = [self.haystack] if self.haystack else []
        offset = len(self.haystack)
        for entry in pending:
            lowered = entry.text.lower()
            # 少数字符小写后长度会变；用小写原文展示，保证摘要偏移和命中对齐。
            if len(lowered) != len(entry.text):
                entry.text = lowered
            if self.entries or chunks:
                chunks.append(_SEPARATOR)
                offset += 1
            self.starts.append(offset)
            self.entries.append(entry)
            chunks.append(lowered)
            offset += len(lowered)
        self.haystack = "".join(chunks)

    # 读回上次存下的索引；版本、会话或前缀版本不符、文件损坏时当作没有，从头建。
    def load(self, path: Path, session_id: str) -> None:
        self.loaded = True
        try:
            data = json.loads(path.read_bytes())
            if data["version"] != _FILE_VERSION or data["session"] != session_id or data["revision"] != self.revision:
                return
            entries = [_Entry(int(seq), str(message_id), str(kind), str(ts), str(text))
                       for seq, message_id, kind, ts, text in data["entries"]]
            through = int(data["through"])
        except FileNotFoundError:
            return
        except (OSError, ValueError, KeyError, TypeError) as error:
            _logger.warning("会话正文索引无法读取，将重建: %s (%s)", path.name, error)
            return
        self._append(entries)
        self.through = through
        self.saved_entries = len(self.entries)

    # 首建完成或新增够多时原子替换索引文件；写失败只影响下次重启的首查速度。
    def save(self, path: Path, session_id: str) -> None:
        if self.saved_entries >= 0 and len(self.entries) - self.saved_entries < _SAVE_AFTER_ENTRIES:
            return
        payload = json.dumps({
            "version": _FILE_VERSION, "session": session_id, "revision": self.revision, "through": self.through,
            "entries": [[entry.seq, entry.message_id, entry.kind, entry.timestamp, entry.text] for entry in self.entries],
        }, ensure_ascii=False, separators=(",", ":")).encode()
        temporary = path.with_suffix(".tmp")
        try:
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(payload)
            os.replace(temporary, path)
        except OSError as error:
            _logger.warning("会话正文索引无法保存: %s (%s)", path.name, error)
            return
        self.saved_entries = len(self.entries)

    def search(self, needle: str, limit: int, offset: int, through: int) -> tuple[list[TextHit], int, bool]:
        """先找每条消息的第一处，再只为本页计数。同一条优先正文，源码只作补充。"""
        firsts: dict[int, int] = {}
        at = self.haystack.find(needle)
        while at >= 0:
            index = bisect_right(self.starts, at) - 1
            entry = self.entries[index]
            if entry.seq > through:
                break
            if entry.kind != "source" or index - 1 not in firsts:
                firsts[index] = at - self.starts[index]
            if index + 1 == len(self.starts):
                break
            at = self.haystack.find(needle, self.starts[index + 1])
        end = max(0, len(firsts) - offset)
        hits = []
        for index in list(firsts)[max(0, end - limit):end]:
            start = self.starts[index]
            count = self.haystack.count(needle, start, start + len(self.entries[index].text))
            hits.append(self._hit(index, firsts[index], count, len(needle)))
        return hits, len(firsts), False

    def _hit(self, index: int, offset: int, count: int, size: int) -> TextHit:
        entry = self.entries[index]
        text = entry.text
        start = max(0, offset - _SNIPPET_BEFORE)
        before = " ".join(text[start:offset].split())
        after = " ".join(text[offset + size:offset + size + _SNIPPET_AFTER].split())
        return TextHit(
            message_id=entry.message_id, seq=entry.seq, part_index=entry.part_index, kind=entry.kind, timestamp=entry.timestamp, count=count,
            before=("…" if start else "") + before, match=text[offset:offset + size],
            after=after + ("…" if offset + size + _SNIPPET_AFTER < len(text) else ""),
        )


class TextIndexes:
    """MessageLog 持有的会话正文索引；调用者在同一只读快照内传入连接、上界与前缀版本。"""

    def __init__(self, directory: Path) -> None:
        self._directory = directory
        self._lock = threading.Lock()
        self._sessions: OrderedDict[tuple[str, bool], _SessionText] = OrderedDict()

    def _path(self, session_id: str) -> Path:
        return self._directory / f"{hashlib.sha256(session_id.encode()).hexdigest()[:32]}.json"

    def _session(self, key: tuple[str, bool], revision: int | None) -> _SessionText:
        with self._lock:
            current = self._sessions.get(key)
            if current is None or current.revision != revision:
                current = _SessionText(revision)
                self._sessions[key] = current
            self._sessions.move_to_end(key)
            while len(self._sessions) > _CACHED_SESSIONS:
                self._sessions.popitem(last=False)
            return current

    def search(
        self, connection: sqlite3.Connection, session_id: str, *,
        query: str, head: int, revision: int | None, limit: int,
        tools: bool = False, offset: int = 0, through_seq: int | None = None,
    ) -> TextSearch:
        needle = query.strip().lower()
        session = self._session((session_id, tools), revision)
        # 同一会话的首建（或读回）只做一次：并发的第二个查询等它完成后直接查。
        with session.lock:
            path = self._path(session_id)
            if not tools and not session.loaded:
                session.load(path, session_id)
            session.extend(connection, session_id, head, tools)
            if not tools:
                session.save(path, session_id)
            through = head if through_seq is None else min(head, through_seq)
            if not needle:
                return TextSearch(hits=(), total=0, capped=False, through_seq=through)
            hits, total, capped = session.search(needle, limit, offset, through)
        return TextSearch(hits=tuple(hits), total=total, capped=capped, through_seq=through)

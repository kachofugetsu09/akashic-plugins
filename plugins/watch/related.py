"""按需从目录和 Watch 日志取证。缓存仅存本代进程，查询不修改来源。"""

from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import lru_cache
from pathlib import Path
from threading import Lock
from urllib.parse import unquote

from plugins.ledger.contract import MessageCatalog, is_user_input

from .events import clip, read_day
from .sessions import _derive_title, _is_internal_session, _message_text, _scope_value

_URL = re.compile(r"(?:https?://|www\.)([a-z0-9.-]+)(/[^\s?#]*)?", re.IGNORECASE)
_ROUTE = re.compile(r"^- (\d\d:\d\d) #(e\d+) .*? → (log|inbox|wake)(?:[｜（]|$)")
_POINT = re.compile(r"(?:这|那|刚才|刚刚|昨天|昨晚|上次|之前|前面|刚看)")


def _urls(text: str) -> set[str]:
    return {
        host.lower().removeprefix("www.") + unquote(path).lower().rstrip("/.,，。)").removesuffix(".git")
        for host, path in _URL.findall(text)
    }


@lru_cache(maxsize=4096)
def _terms(text: str) -> frozenset[str]:
    s = unquote(text).casefold()
    words = set(re.findall(r"[a-z][a-z0-9]+|\d+[a-z]+|\d{2,}", s))
    for span in re.split(
        r"这个|那个|一下|什么|怎么|我的|我们|知道|感觉|好像|自己|应该|还是|时候|就是|比较|现在|一个|可以|今天|已经|刚才|没有|但是|我想|不是|你看|帮我|信息",
        s,
    ):
        words.update(re.findall(r"(?=([一-鿿]{2}))", span))
        words.update(re.findall(r"(?=([一-鿿]{3}))", span))
    words.difference_update(
        "http https com www org html cn a an the and or on at in of from by as for to is are was were be been "
        "but this it its with all that not what why how when where we you they he she can will first more new "
        "use using now your has have here there about just than some into out would should do up if".split()
    )
    for url in _urls(s):
        words.add(url)
        host, _, path = url.partition("/")
        words.add(host)
        if "/" in path:
            words.add("/".join(path.split("/")[:2]))
    return frozenset(words)


@dataclass(frozen=True, slots=True)
class Hit:
    key: str
    at: datetime
    prefix: str
    text: str
    context: str = ""
    link: str = ""

    @property
    def line(self) -> str:
        return self.prefix + " " + clip(self.text, 135)


def _rank(
    query: str,
    rows: list[Hit],
    now: datetime,
    limit: int,
    *,
    context: str = "",
    recent: bool = False,
) -> list[Hit]:
    terms, extra = _terms(query), _terms(context) - _terms(query)
    docs = [(_terms(r.text + " " + r.link), _terms(r.context)) for r in rows]
    counts = Counter(t for body, _ in docs for t in body)

    def anchor(t: str) -> bool:
        return len(t) >= 3 and not t.isdigit()

    def weight(t: str) -> float:
        # 冷启动只有一两条时，保留完整短语的区分度。
        return math.log1p(max(4, len(rows)) / max(1, counts[t])) * (2 if anchor(t) else 0.22 if t.isdigit() else 1)

    scored: list[tuple[float, Hit, frozenset[str]]] = []
    for r, (body, around) in zip(rows, docs, strict=True):
        hours = (now - r.at).total_seconds() / 3600
        if hours < 0:
            continue
        direct = terms & body
        adjacent = (terms & around) - direct
        weak = extra & body
        score = sum(weight(t) for t in sorted(direct)) + 0.35 * sum(weight(t) for t in sorted(adjacent))
        score += (0.55 if recent else 0.32) * sum(weight(t) for t in sorted(weak)) / (1 + hours / 8)
        score /= (1 + len(body) / 80) ** 0.5 * (1 + hours / 96)
        if recent and hours <= 24:
            score += 4 if "昨" in query and (now.date() - r.at.date()).days == 1 else 2 / (1 + hours)
        if score > 0:
            scored.append((score, r, body))
    seen: set[str] = set()
    kept: list[frozenset[str]] = []
    out: list[Hit] = []
    for _, hit, tokens in sorted(scored, key=lambda x: (x[0], x[1].at), reverse=True):
        urls = _urls(hit.link + " " + hit.text)
        if seen & urls or any(len(old & tokens) >= 0.68 * max(1, len(old | tokens)) for old in kept):
            continue
        out.append(hit)
        seen.update(urls)
        kept.append(tokens)
        if len(out) >= limit:
            break
    return out


class Evidence:
    def __init__(self, catalog: MessageCatalog, target: str, root: Path) -> None:
        self.catalog = catalog
        self.target = target
        self.root = root
        self._lock = Lock()
        self._talks: dict[str, tuple[tuple[int, str, str], tuple[Hit, ...]]] = {}

    def _messages(self, now: datetime, days: int) -> list[Hit]:
        cutoff = now - timedelta(days=days)
        cursor = None
        found: list[Hit] = []
        with self._lock:
            cache: dict[str, tuple[tuple[int, str, str], tuple[Hit, ...]]] = {}
            while True:
                page = self.catalog.sessions(visibility="listed", after=cursor, limit=100)
                for entry in page.items:
                    sid = entry.session_id
                    if (
                        entry.updated_at < cutoff
                        or _is_internal_session(sid)
                        or entry.attributes.learning != "eligible"
                    ):
                        continue
                    try:
                        reader = self.catalog.reader(sid)
                        if reader.deleted or reader.attributes.learning != "eligible":
                            continue
                        cached = self._talks.get(sid)
                        title, project = _derive_title(entry), _scope_value(entry, "project")
                        version = entry.head_seq, title, project
                        if cached is None or cached[0] != version:
                            origin = "主会话" if sid == self.target else f"项目会话「{title}」({sid})"
                            rows: list[Hit] = []
                            if cached and cached[0][1:] == version[1:] and 0 < entry.head_seq - cached[0][0] <= 100:
                                rows.extend(r for r in cached[1] if r.at >= now - timedelta(days=30))
                                messages = reader.read(after_seq=cached[0][0], through_seq=entry.head_seq, limit=100)
                            else:
                                messages = reader.inputs(through_seq=entry.head_seq)
                            for msg in messages:
                                at = msg.recorded_at.astimezone(now.tzinfo)
                                if at < now - timedelta(days=30) or not is_user_input(msg):
                                    continue
                                text = " ".join(_message_text(msg).split())
                                if not text:
                                    continue
                                prev = " ".join(r.text[:120] for r in rows[-2:] if at - r.at < timedelta(hours=12))
                                prefix = f"[{origin} · {at:%m-%d %H:%M} · seq={msg.seq}]"
                                rows.append(
                                    Hit(f"{sid}.{msg.seq}", at, prefix, text[:1800], f"{title} {project} {prev}")
                                )
                            cached = (version, tuple(rows))
                        cache[sid] = cached
                        found.extend(r for r in cached[1] if cutoff <= r.at < now)
                    except (KeyError, FileNotFoundError):
                        continue
                if (
                    not page.next_cursor
                    or page.next_cursor == cursor
                    or not page.items
                    or page.items[-1].updated_at < cutoff
                ):
                    break
                cursor = page.next_cursor
            self._talks = cache
        return found

    def related_talks(
        self, query: str, now: datetime, *, days: int = 7, limit: int = 3
    ) -> list[Hit]:
        return _rank(query, self._messages(now, days), now, limit)

    def related_events(
        self,
        query: str,
        now: datetime,
        *,
        days: int = 7,
        limit: int = 3,
        session: str = "",
        context: str = "",
    ) -> list[Hit]:
        if session and not _is_internal_session(session) and self.catalog.exists(session):
            reader = self.catalog.reader(session)
            if reader.deleted or reader.attributes.learning != "eligible":
                return []
            if not context:
                page = reader.read_tail(limit=80)
                previous = [_message_text(m) for m in page.messages if m.recorded_at < now and is_user_input(m)]
                context = " ".join(t[:160] for t in [v for v in previous if v != query][-2:])
            context += f" {reader.title or ''} {_scope_value(reader.attributes, 'project')}"
        rows: list[Hit] = []
        routes: dict[str, tuple[datetime, str]] = {}
        for i in range(days + 1):
            day = now.date() - timedelta(days=i)
            log = self.root / "log" / f"{day}.md"
            if log.is_file():
                for line in log.read_text(encoding="utf8", errors="replace").splitlines():
                    if m := _ROUTE.match(line):
                        at = datetime.fromisoformat(f"{day}T{m[1]}").replace(tzinfo=now.tzinfo)
                        routes[m[2]] = at, m[3]
            for e in read_day(self.root, day):
                if e.id not in routes:
                    continue
                at, route = routes[e.id]
                if not now - timedelta(days=days) <= at < now:
                    continue
                prefix = f"#{e.id} [{clip(e.source, 48)}] {at:%m-%d %H:%M} (原判:{route})"
                rows.append(Hit(e.id, at, prefix, " ".join((e.title + " " + e.text[:420]).split()), link=e.url))
        short = len(query) <= 36 and bool(_POINT.search(query))
        matches = _rank(query, rows, now, limit, context=context.strip(), recent=short)
        if short and len(query) <= 18 and not matches:
            # 仅在指代明确、最近有单一可核对链接时补一条。时间相近本身不足以确认主题。
            anchors = [r for r in rows if r.link and now - r.at <= timedelta(minutes=30)]
            if len(anchors) == 1:
                return anchors
        return matches

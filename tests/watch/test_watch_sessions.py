"""Watch 跨会话按需只读查阅单测。"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from plugins.ledger.contract import (
    ContentPart,
    Input,
    Message,
    MessagePage,
    Output,
    SessionAttributes,
    SessionEntry,
    SessionPage,
)
from plugins.watch.sessions import (
    SessionExplorer,
    list_akashic_sessions,
    read_akashic_session_digest,
)
from plugins.watch.tools import WatchSessionsTool


def _msg(seq: int, sid: str, recorded_at: datetime, *, user: bool, text: str, finish: str = "complete") -> Message:
    body: Any = (
        Input(parts=(ContentPart("text", text),))
        if user
        else Output(parts=(ContentPart("text", text),), finish=finish)
    )
    return Message(
        seq=seq,
        message_id=f"m-{seq}",
        session_id=sid,
        author="user" if user else "assistant",
        source="channel" if user else "dialogue",
        recorded_at=recorded_at,
        body=body,
        metadata={},
    )


class _FakeReader:
    def __init__(self, entry: SessionEntry, messages: list[Message], *, deleted: bool = False) -> None:
        self._entry = entry
        self._messages = messages
        self._deleted = deleted

    @property
    def deleted(self) -> bool:
        return self._deleted

    @property
    def attributes(self) -> SessionAttributes:
        return self._entry.attributes

    @property
    def title(self) -> str | None:
        return self._entry.title

    def read_tail(self, *, before_seq: int | None = None, through_seq: int | None = None, limit: int = 100) -> MessagePage:
        pool = [m for m in self._messages if (before_seq is None or m.seq < before_seq)]
        sliced = tuple(pool[-limit:])
        has_more = len(pool) > limit
        return MessagePage(
            messages=sliced,
            attachments={},
            bindings={},
            through_seq=sliced[-1].seq if sliced else -1,
            has_more=has_more,
        )

    def read(self, *, after_seq: int = -1, limit: int = 100) -> tuple[Message, ...]:
        pool = [m for m in self._messages if m.seq > after_seq]
        return tuple(pool[:limit])


class _FakeCatalog:
    def __init__(self, entries: list[tuple[SessionEntry, list[Message], bool]]) -> None:
        self._entries = entries
        self._map = {e.session_id: (e, msgs, deleted) for e, msgs, deleted in entries}

    def sessions(self, *, visibility: str = "listed", after: tuple[str, str] | None = None, limit: int = 100) -> SessionPage:
        items = tuple(e for e, _, deleted in self._entries if not deleted and e.attributes.visibility == visibility)
        return SessionPage(items=items[:limit], total=len(items), next_cursor=None)

    def exists(self, session_id: str) -> bool:
        return session_id in self._map

    def reader(self, session_id: str) -> Any:
        e, msgs, deleted = self._map[session_id]
        return _FakeReader(e, msgs, deleted=deleted)


class _FakeRuntime:
    zone = timezone(timedelta(hours=8))


def _sample_catalog(now: datetime) -> _FakeCatalog:
    t_recent = now - timedelta(hours=3)
    t_stale = now - timedelta(days=5)

    m_ok_1 = _msg(
        0,
        "akashic:proj1",
        t_recent - timedelta(hours=1),
        user=True,
        text="<system-reminder>内部注入</system-reminder>\n我想给阅读界面调一下浅色纸面配色",
    )
    m_ok_2 = _msg(1, "akashic:proj1", t_recent - timedelta(minutes=30), user=False, text="中间过程输出", finish="continue")
    m_ok_3 = _msg(2, "akashic:proj1", t_recent, user=False, text="已经把默认浅色纸面提亮并合入 PR #148。")
    m_priv = _msg(0, "akashic:nomem", t_recent, user=True, text="无记忆项目的私密小玩具实验")
    m_del = _msg(0, "akashic:deleted", t_recent, user=True, text="已删除会话")
    m_hidden = _msg(0, "akashic:hidden", t_recent, user=True, text="非公开会话")

    entries = [
        (
            SessionEntry("akashic:main", t_recent, t_recent, SessionAttributes(learning="eligible"), None, 10, 11, None, "主会话"),
            [],
            False,
        ),
        (
            SessionEntry(
                "akashic:proj1",
                t_recent,
                t_recent,
                SessionAttributes.scoped({"project": "p_design"}, learning="eligible"),
                None,
                2,
                3,
                m_ok_1,
                "浅色纸面调优",
            ),
            [m_ok_1, m_ok_2, m_ok_3],
            False,
        ),
        (
            SessionEntry(
                "akashic:nomem",
                t_recent,
                t_recent,
                SessionAttributes.scoped({"project": "p_toys"}, learning="excluded"),
                None,
                0,
                1,
                m_priv,
                "小玩具工坊",
            ),
            [m_priv],
            False,
        ),
        (
            SessionEntry(
                "akashic:deleted",
                t_recent,
                t_recent,
                SessionAttributes(learning="eligible"),
                None,
                0,
                1,
                m_del,
                "已删",
            ),
            [m_del],
            True,
        ),
        (
            SessionEntry(
                "akashic:hidden",
                t_recent,
                t_recent,
                SessionAttributes(visibility="internal", learning="eligible"),
                None,
                0,
                1,
                m_hidden,
                "隐藏",
            ),
            [m_hidden],
            False,
        ),
        (
            SessionEntry("programmatic:watch-1", t_recent, t_recent, SessionAttributes(learning="eligible"), None, 1, 2, None, "后台"),
            [],
            False,
        ),
        (
            SessionEntry("akashic:old", t_stale, t_stale, SessionAttributes(learning="eligible"), None, 1, 2, None, "一周前"),
            [],
            False,
        ),
    ]
    return _FakeCatalog(entries)


def test_list_and_read_akashic_sessions_respects_learning_boundary() -> None:
    now = datetime(2026, 12, 14, 18, 0, tzinfo=timezone(timedelta(hours=8)))
    catalog = _sample_catalog(now)

    listed = list_akashic_sessions(catalog, now, exclude_session="akashic:main", hours=72, limit=10)
    assert [s["session_id"] for s in listed["sessions"]] == ["akashic:proj1"]
    assert listed["sessions"][0]["project"] == "p_design"
    assert listed["filtered_out"]["excluded_learning"] == 1
    assert listed["filtered_out"]["target"] == 1
    assert listed["filtered_out"]["internal"] == 1
    assert listed["filtered_out"]["stale"] == 1

    # 正常读 eligible 会话：剥离 system-reminder 并跳过 continue 中间态
    dig = read_akashic_session_digest(catalog, "akashic:proj1", now)
    assert "浅色纸面配色" in dig["digest"]
    assert "内部注入" not in dig["digest"]
    assert "PR #148" in dig["digest"]
    assert "中间过程输出" not in dig["digest"]
    assert dig["skipped_non_dialog_messages"] == 1

    # 尝试硬读 excluded 无记忆会话、已删除会话、非公开会话与内部会话均必须拒绝
    with pytest.raises(ValueError, match="无记忆"):
        read_akashic_session_digest(catalog, "akashic:nomem", now)
    with pytest.raises(ValueError, match="已删除"):
        read_akashic_session_digest(catalog, "akashic:deleted", now)
    with pytest.raises(ValueError, match="非公开"):
        read_akashic_session_digest(catalog, "akashic:hidden", now)
    with pytest.raises(ValueError, match="内部系统会话"):
        read_akashic_session_digest(catalog, "programmatic:watch-1", now)


def test_read_akashic_session_digest_preserves_head_anchor_on_long_session() -> None:
    now = datetime(2026, 12, 14, 18, 0, tzinfo=timezone(timedelta(hours=8)))
    t0 = now - timedelta(hours=5)
    msgs = [_msg(0, "akashic:long", t0, user=True, text="开头核心目标：设计个人知识库同步方案")]
    for idx in range(1, 9):
        msgs.append(_msg(idx, "akashic:long", t0 + timedelta(minutes=idx * 10), user=(idx % 2 == 0), text=f"第 {idx} 轮推进记录"))
    entry = SessionEntry(
        "akashic:long",
        t0,
        msgs[-1].recorded_at,
        SessionAttributes(learning="eligible"),
        None,
        len(msgs) - 1,
        len(msgs),
        msgs[0],
        "知识库同步",
    )
    catalog = _FakeCatalog([(entry, msgs, False)])

    dig = read_akashic_session_digest(catalog, "akashic:long", now, max_turns=3, max_chars=1200)
    assert dig["used_head_anchor"] is True
    assert "开头核心目标：设计个人知识库同步方案" in dig["digest"]
    assert "第 8 轮推进记录" in dig["digest"]
    assert "……（中间对话已略）……" in dig["digest"]


@pytest.mark.asyncio
async def test_session_explorer_and_watch_sessions_tool() -> None:
    now = datetime(2026, 12, 14, 18, 0, tzinfo=timezone(timedelta(hours=8)))
    catalog = _sample_catalog(now)
    explorer = SessionExplorer(catalog, "akashic:main")

    listed = await explorer.list_sessions(now, hours=72, limit=10)
    assert [s["session_id"] for s in listed["sessions"]] == ["akashic:proj1"]
    assert listed["filtered_out"]["excluded_learning"] == 1

    tool = WatchSessionsTool(_FakeRuntime(), explorer)  # type: ignore[arg-type]

    # 参数校验：read 缺 session_id、未知额外字段均被拒绝
    bad_missing = await tool.prepare({"action": "read"})
    assert isinstance(bad_missing, str) and "session_id" in bad_missing
    bad_extra = await tool.prepare({"action": "list", "unknown_field": "x"})
    assert isinstance(bad_extra, str) and "参数错误" in bad_extra

    # 正常 list 与 read 调用
    prepared_list = await tool.prepare({"action": "list", "hours": 0, "limit": 5})
    assert isinstance(prepared_list, dict)
    list_res = await tool.invoke("k-list", prepared_list)
    assert list_res.outcome == "success"
    list_payload = json.loads(str(list_res.parts[0].value))
    assert "akashic:proj1" in [s["session_id"] for s in list_payload["sessions"]]
    assert "akashic:old" in [s["session_id"] for s in list_payload["sessions"]]

    prepared_read = await tool.prepare({"action": "read", "session_id": "akashic:proj1"})
    assert isinstance(prepared_read, dict)
    read_res = await tool.invoke("k-read", prepared_read)
    assert read_res.outcome == "success"
    read_payload = json.loads(str(read_res.parts[0].value))
    assert "PR #148" in read_payload["digest"]

    # 硬读无记忆会话返回 error
    denied_res = await tool.invoke("k-deny", {"action": "read", "session_id": "akashic:nomem"})
    assert denied_res.outcome == "error"
    assert "无记忆" in str(denied_res.parts[0].value)

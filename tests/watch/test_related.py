"""Cross-session evidence and side-effect-free policy checks."""

from __future__ import annotations

import copy
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from plugins.ledger.contract import Message, SessionAttributes
from plugins.watch import plugin, watcher
from plugins.watch.events import Event, EventLog
from plugins.watch.related import Evidence
from plugins.watch.tools import EvidenceTool, register_watch_tools

from .test_autonomous_follow import make_runtime
from .test_watch_sessions import _msg


class Catalog:
    def __init__(self, now: datetime) -> None:
        self.entries: list[Any] = []
        self.readers: dict[str, Any] = {}
        self.now = now

    def add(
        self,
        sid: str,
        text: str,
        *,
        title: str = "",
        project: str = "",
        excluded: bool = False,
        deleted: bool = False,
        user: bool = True,
        age: int = 2,
    ) -> None:
        at = self.now - timedelta(hours=age)
        m = _msg(0, sid, at, text=text, user=user)
        attrs = SessionAttributes(
            learning="excluded" if excluded else "eligible",
            scope=(("project", project),) if project else (),
        )
        self.entries.append(
            SimpleNamespace(
                session_id=sid,
                title=title,
                attributes=attrs,
                head_seq=0,
                updated_at=at,
                first_message=m,
            )
        )
        reader = MagicMock(deleted=deleted, attributes=attrs)
        reader.title = title
        reader.inputs.return_value = (m,)
        reader.read_tail.return_value = SimpleNamespace(messages=(m,))
        self.readers[sid] = reader

    def sessions(
        self, *, visibility: str, after: tuple[str, str] | None, limit: int
    ) -> Any:
        assert visibility == "listed"
        start = int(after[1]) if after else 0
        rows = sorted(self.entries, key=lambda e: e.updated_at, reverse=True)[
            start : start + 2
        ]
        next_cursor = (
            ("page", str(start + 2)) if start + 2 < len(self.entries) else None
        )
        return SimpleNamespace(items=rows, next_cursor=next_cursor)

    def reader(self, sid: str) -> Any:
        return self.readers[sid]

    def exists(self, sid: str) -> bool:
        return sid in self.readers


NOW = datetime(2026, 4, 10, 14, 30, tzinfo=UTC)


def evidence(tmp_path: Path, catalog: Any) -> Evidence:
    return Evidence(catalog, "chat:main", tmp_path)


def test_all_pages_cached_and_revoked(tmp_path: Path) -> None:
    c = Catalog(NOW)
    for sid in ["scheduler:a", "subagent:b", "programmatic:c"]:
        c.add(sid, "magnetar")
    c.add("chat:hidden", "magnetar", excluded=True)
    c.add("chat:deleted", "magnetar", deleted=True)
    c.add("chat:output", "magnetar", user=False)
    c.add("chat:old", "magnetar", age=200)
    c.add("chat:future", "magnetar", age=-1)
    c.add("chat:main", "magnetar 第一版")
    c.add(
        "chat:work",
        "<system-reminder>hidden</system-reminder>magnetar 另案",
        title="新脉冲",
        project="天象模拟",
    )
    index = evidence(tmp_path, c)
    a = index.related_talks("magnetar", NOW, limit=10)
    assert {r.key for r in a} == {"chat:main.0", "chat:work.0"}
    assert any("[主会话 · 04-10 12:30 · seq=0]" in r.line for r in a)
    assert any(
        "[项目会话「新脉冲」(chat:work) · 04-10 12:30 · seq=0]" in r.line for r in a
    )
    assert all("hidden" not in r.line for r in a)
    for q in ["天象模拟", "新脉冲"]:
        assert index.related_talks(q, NOW)[0].key == "chat:work.0"
    c.reader("chat:work").inputs.assert_called_once()
    c.reader("chat:work").deleted = True
    assert not index.related_talks("天象模拟", NOW)
    assert len(index.related_talks("magnetar", NOW, days=12)) == 2


def test_incremental_query_uses_earlier_context_only(tmp_path: Path) -> None:
    c = Catalog(NOW)
    c.add("chat:p", "灯塔波段", title="讨论")
    index = evidence(tmp_path, c)
    index.related_talks("灯塔波段", NOW)
    c.entries[0].head_seq = 1
    c.reader("chat:p").read.return_value = (
        _msg(1, "chat:p", NOW - timedelta(minutes=2), text="今夜再观察", user=True),
    )
    assert [r.key for r in index.related_talks("灯塔波段", NOW)] == [
        "chat:p.0",
        "chat:p.1",
    ]
    c.reader("chat:p").read.assert_called_once_with(
        after_seq=0, through_seq=1, limit=100
    )
    assert not index.related_talks("今夜再观察", NOW - timedelta(hours=1))
    c.entries[0].title = "新景"
    assert not index.related_talks("讨论", NOW)


def test_fold_repo_url_and_near_duplicates(tmp_path: Path) -> None:
    c = Catalog(NOW)
    c.add("chat:x", "参考 https://Example.org/arc/silver.git?a=2")
    c.add("chat:y", "先用这里 https://example.org/arc/silver#readme")
    c.add("chat:z", "看看 https://example.org/arc/carbon")
    r = evidence(tmp_path, c).related_talks("silver", NOW)
    assert len(r) == 1
    assert len(evidence(tmp_path, c).related_talks("example.org", NOW)) == 2


def observe(root: Path, now: datetime) -> Event:
    event = Event(
        "e501",
        "剪藏",
        now.isoformat(),
        "水晶花园 导览手册",
        "南门入口",
        "https://example.org/guide",
    )
    EventLog(root).append([event], now)
    (root / "log").mkdir(exist_ok=True)
    (root / "log" / f"{now:%Y-%m-%d}.md").write_text(
        f"- {now:%H:%M} #e501 [剪藏] 水晶花园 → log｜无事（model）\n"
    )
    return event


def test_reverse_route_cutoff_and_deixis(tmp_path: Path) -> None:
    c = Catalog(NOW)
    c.add("chat:q", "不相关", title="水晶花园")
    c.add("chat:empty", "普通聊天", title="闲聊")
    index = evidence(tmp_path, c)
    observe(tmp_path, NOW - timedelta(minutes=5))
    assert not index.related_events("水晶花园", NOW - timedelta(minutes=10))
    assert not index.related_events("水晶花园", NOW + timedelta(days=9))
    assert index.related_events("入口", NOW, session="chat:q")[0].line.startswith(
        "#e501 [剪藏] 04-10 14:25 (原判:log)"
    )
    assert index.related_events("刚才那个呢", NOW, session="chat:empty")[0].key == "e501"
    (tmp_path / "log" / "2026-04-10.md").unlink()
    assert not index.related_events("水晶花园", NOW)


@pytest.mark.asyncio
async def test_related_tool_both(tmp_path: Path) -> None:
    rt = make_runtime(tmp_path)
    now = datetime.now(rt.zone)
    c = Catalog(now)
    c.add("chat:p", "水晶花园的游览", title="周末")
    rt.ctx.require.return_value = c
    observe(rt.root, now - timedelta(minutes=3))
    tool = EvidenceTool(rt)
    for bad in [
        {"query": " "},
        {"query": "a", "limit": 0},
        {"query": "a", "days": 31},
        {"query": "a", "direction": "send"},
    ]:
        assert isinstance(await tool.prepare(bad), str)
    for direction in ["both", "events", "talks"]:
        args = await tool.prepare({"direction": direction, "query": "水晶花园"})
        assert not isinstance(args, str)
        result = await tool.invoke("", args)
        text = str(result.parts[0].value)
        assert result.outcome == "success"
        assert ("#e501" in text) == (direction != "talks")
        assert ("seq=0" in text) == (direction != "events")


@pytest.mark.asyncio
async def test_watcher_tool_is_optional_and_bounded(tmp_path: Path) -> None:
    files = watcher.Files(tmp_path, ("watch",))
    ev = observe(tmp_path, NOW)
    lookup = AsyncMock(return_value="项目原话")
    seen = []

    async def complete(model: Any, messages: Any, tools: Any) -> watcher.Reply:
        seen.append([t["function"]["name"] for t in tools])
        assert messages[1]["content"] == "常驻"
        if len(seen) < 3:
            call = watcher.Call(
                "c",
                "related_talks",
                {"query": "花园", "days": 0 if len(seen) == 1 else 7},
            )
        else:
            assert messages[-2]["content"] == "项目原话"
            call = watcher.Call("d", "decide", {"items": [{"id": ev.id, "to": "log"}]})
        return watcher.Reply("", (call,), "test")

    outcome = await watcher.judge(
        complete, ["test"], "常驻", "尾部", [ev], files, lambda _: None, 3, lookup
    )
    assert (
        outcome.model == "test"
        and "related_talks" in seen[0]
        and seen[-1] == ["decide"]
    )
    lookup.assert_awaited_once_with("花园", 7)

    async def legacy(model: Any, messages: Any, tools: Any) -> watcher.Reply:
        assert not any(t["function"]["name"] == "related_talks" for t in tools)
        return watcher.Reply(
            "",
            (watcher.Call("d", "decide", {"items": [{"id": ev.id, "to": "log"}]}),),
            "test",
        )

    assert (
        await watcher.judge(legacy, ["test"], "", "", [ev], files, lambda _: None)
    ).model == "test"


@pytest.mark.asyncio
async def test_verify_reads_disk_and_never_dispatches(tmp_path: Path) -> None:
    rt = make_runtime(tmp_path)
    rt.ctx.require.return_value = Catalog(NOW)
    now = datetime.now(rt.zone)
    observe(rt.root, now)
    (tmp_path / "memory/topics").mkdir(parents=True)
    (tmp_path / "memory/MEMORY.md").write_text("记忆甲")
    (tmp_path / "memory/topics/user.md").write_text("画像乙")
    (rt.root / "cases.md").write_text("- 判例丙")
    (rt.root / "WATCH.md").write_text("## 留意\n- 规则丁\n")
    before = copy.deepcopy(rt.state)

    def disk() -> dict[Path, bytes]:
        return {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}

    original = disk()
    rt._wake = AsyncMock()
    rt._save = AsyncMock()
    rt._record = AsyncMock()

    async def model(model: Any, messages: Any, tools: Any) -> watcher.Reply:
        assert all(
            k in messages[1]["content"]
            for k in ["记忆甲", "画像乙", "判例丙", "规则丁"]
        )
        assert "#t202604101430_2 [到点查看]" in messages[2]["content"]
        return watcher.Reply(
            "",
            (
                watcher.Call(
                    "d",
                    "decide",
                    {
                        "items": [
                            {"id": "e501", "to": "inbox"},
                            {
                                "id": "t202604101430_2",
                                "to": "wake",
                                "order": 1,
                                "why": "待核对",
                            },
                            {"id": "trial", "to": "log"},
                        ]
                    },
                ),
            ),
            "test",
        )

    rt._complete = model
    tool = EvidenceTool(rt, verify=True)
    args = await tool.prepare(
        {
            "events": [
                {"event_id": "#e501"},
                {"timed": True, "at": "2026-04-10T14:30:00+08:00", "title": "按约核对"},
                {"id": "trial", "source": "试验", "text": "普通"},
            ]
        }
    )
    assert not isinstance(args, str)
    result = await tool.invoke("", args)
    assert result.outcome == "success", result
    assert json.loads(str(result.parts[0].value))[1] == {
        "id": "t202604101430_2",
        "to": "wake",
        "order": 1,
        "why": "待核对",
        "urgent": False,
    }
    for bad in [
        [],
        [{"event_id": "e501"}] * 13,
        [{"event_id": "e999"}],
        [{"event_id": "e501", "source": "伪造"}],
        [{"event_id": "e501"}] * 2,
        [{"source": "缺内容"}],
    ]:
        assert (await tool.invoke("", {"events": bad})).outcome == "error"
    assert rt.state == before and disk() == original
    for mock in [rt._wake, rt._record, rt._save]:
        mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_pointer_and_tool_registration(tmp_path: Path) -> None:
    rt = make_runtime(tmp_path)
    now = datetime.now(rt.zone)
    c = Catalog(now)
    c.add("chat:p", "水晶花园", title="出行")
    rt.ctx.require.return_value = c
    observe(rt.root, now - timedelta(minutes=3))
    ctx = MagicMock(config={"target": "chat:main"})
    ctx.workspace_root.return_value = rt.root
    ctx.runtime.workspace = tmp_path
    ctx.data_root = tmp_path / "data"
    ctx.require.return_value = c
    ctx.provide = AsyncMock()
    ctx.inject = AsyncMock()
    ctx.on = AsyncMock()
    await plugin.apply(ctx)
    child = MagicMock()
    child.require.return_value.register = AsyncMock()
    cb = next(
        call.args[1]
        for call in ctx.inject.await_args_list
        if call.kwargs["name"] == "pointer"
    )
    await cb(child)
    pointer = child.require.return_value.register.await_args.kwargs["prepare"]
    for sid in ["chat:p", "chat:main", "programmatic:hidden"]:
        m: Message = _msg(2, sid, now, user=True, text="水晶花园的手册呢")
        data = await pointer((m,), "channel")
        if sid != "chat:main":
            assert data == {}
            continue
        item = data["reminders"][0]
        assert not item["replay"]
        assert "watch/notes.md" in item["text"] and "watch_related" in item["text"]
        assert "#e501" not in item["text"]
    child.require.return_value.declare_group = AsyncMock()
    await register_watch_tools(child, rt, rt.config, description="test")
    assert {"watch_verify_rules", "watch_related"} <= {
        a.kwargs.get("name")
        for a in child.require.return_value.register.await_args_list
    }

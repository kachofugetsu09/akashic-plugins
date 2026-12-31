from __future__ import annotations

import asyncio
import json
from contextlib import nullcontext
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from plugins.herdr.client import LocalHerdrClient
from plugins.herdr.protocol import HerdrError, MachineConfig
from plugins.herdr.remote_bridge import RemoteHerdrClient
from plugins.herdr.service import HerdrService
from plugins.herdr.tools import register_tools
from plugins.jobs.contract import JOB_NOTICES, JobWatch
from plugins.ledger.contract import ContentPart, Input, Message, Output
from plugins.tools.contract import TOOLS


class Fleet:
    def __init__(self, tmp_path: Path) -> None:
        self.svc = HerdrService(tmp_path)
        self.ctx = Mock()
        self.tools = Mock(declare_group=AsyncMock(), register=AsyncMock())
        self.ctx.require.return_value = self.tools
        self.notices = Mock()
        self.jobs: list[JobWatch] = []
        self.notices.watch.side_effect = self.jobs.append
        self.svc.watches.bind(self.notices)
        self.ctx.borrow.side_effect = lambda key: nullcontext(self.notices if key == JOB_NOTICES else None)
        self.client = Mock(machine=self.svc.registry.get("local"), ensure_server=AsyncMock())
        self.client.chat_block = LocalHerdrClient(self.client.machine).chat_block
        self.client.file_mtime = AsyncMock(return_value=None)
        self.svc._clients["local"] = self.client
        self.agent = {"pane_id": "p", "agent_status": "idle", "state_change_seq": 3, "name": "agent"}
        self.client.snapshot = AsyncMock(
            return_value={
                "workspaces": [{"workspace_id": "w"}],
                "tabs": [{"tab_id": "t", "workspace_id": "w"}],
                "panes": [{"pane_id": "p", "tab_id": "t", "agent": "codex", "terminal_id": "term"}],
                "agents": [self.agent],
            }
        )
        self.client.call = AsyncMock(return_value={"read": {"text": "Allow? (y/n)"}})
        self.entries: dict[str, Any] = {}

    async def register(self) -> None:
        await register_tools(self.ctx, self.svc)
        self.ctx.require.assert_called_once_with(TOOLS)
        self.entries = {c.kwargs["name"]: c.kwargs for c in self.tools.register.await_args_list}

    async def call(
        self, name: str, *, fail: bool = False, source: bool = True, session: str = "session", **kwargs: Any
    ) -> dict[str, Any]:
        async with self.entries["herdr_" + name]["open"]({}) as tool:
            prepared = await tool.prepare(kwargs, Mock(messages=[Mock(session_id=session)]) if source else None)
            if isinstance(prepared, str):
                assert fail, prepared
                return {"error": prepared}
            result = await tool.invoke("id", prepared)
            data = json.loads(result.parts[0].value)
            assert result.outcome == ("error" if fail else "success"), data
            return data


@pytest.fixture
def fleet(tmp_path: Path) -> Fleet:
    return Fleet(tmp_path)


@pytest.mark.asyncio
async def test_list(fleet: Fleet) -> None:
    await fleet.register()
    assert fleet.tools.declare_group.await_args_list[-1].kwargs["always_on"] is False
    assert {"herdr_list", "herdr_read", "herdr_send", "herdr_answer", "herdr_spawn"} <= fleet.entries.keys()
    for name, entry in fleet.entries.items():
        assert entry["parallel"] == entry["idempotent"] == (name in ("herdr_read", "herdr_list", "herdr_models"))
        assert entry["parameters"]["additionalProperties"] is False
    data = await fleet.call("list", machine_id="local", status="idle")
    assert data["panes"][0]["state_change_seq"] == 3
    assert data["machines"][0]["online"] and "projects" not in data["machines"][0]
    assert not (await fleet.call("list", status="working"))["panes"]
    fleet.agent["agent_status"] = "blocked"
    assert (await fleet.call("list", refresh=True))["panes"][0]["has_approval"]


@pytest.mark.asyncio
async def test_roster_finds_task_behind_long_tool_output(fleet: Fleet, tmp_path: Path) -> None:
    await fleet.register()
    log = tmp_path / "rollout.jsonl"
    rows = [
        {"type": "response_item", "payload": {"type": "message", "role": "user", "content": [
            {"type": "input_text", "text": "定位回归"}, {"type": "input_image", "image_url": "data:image/png;base64," + "A" * 400000},
        ]}},
        {"type": "response_item", "payload": {"type": "function_call_output", "output": "x" * 360000}},
        {"type": "response_item", "payload": {"type": "message", "role": "assistant",
            "content": [{"type": "output_text", "text": "正在验证"}]}},
    ]
    log.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    pane = fleet.client.snapshot.return_value["panes"][0]
    pane["agent_session"] = {"kind": "path", "value": str(log)}
    client = LocalHerdrClient(fleet.client.machine)
    fleet.client.task_inputs = client.task_inputs
    row = (await fleet.call("list", preview=True))["panes"][0]
    assert row["task"] == "定位回归" and row["latest"]["text"] == "正在验证"
    assert not fleet.svc._pending_tools
    assert "base64" not in str(row)


@pytest.mark.asyncio
async def test_roster_filters_before_opt_in_preview_and_keeps_current_turn_only(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await fleet.register()
    snapshot = fleet.client.snapshot.return_value
    snapshot["workspaces"][0].update(label="Paper", branch="topic/roster")
    fleet.svc.rename_session("local", "p", "测试联系人")
    chat = AsyncMock(return_value={
        "settings": {"model": "test-sol", "effort": "low", "speed": "fast", "permission": "plan"},
        "items": [
            {"kind": "assistant", "text": "last answer"},
            {"kind": "user", "text": "fix tests"},
            {"kind": "thinking", "text": "private"},
        ],
    })
    monkeypatch.setattr(fleet.svc, "get_chat", chat)
    assert (await fleet.call("list", query="paper"))["panes"][0]["title"] == "测试联系人"
    assert not (await fleet.call("list", query="other", preview=True))["panes"]
    assert not (await fleet.call("list", watching_only=True))["panes"]
    chat.assert_not_awaited()
    roster = await fleet.call("list", query="联系人", preview=True)
    first = roster["panes"][0]
    assert first["task"] == "fix tests" and "latest" not in first and "private" not in str(first)
    assert (first["model"], first["effort"], first["speed"]) == ("test-sol", "low", "fast")
    assert first["permission"] == "plan"
    chat.return_value["items"].append({"kind": "tool", "tool": {
        "name": "run", "summary": "pytest", "result": "raw output", "is_error": True, "done": True,
    }})
    await fleet.call("follow", pane_id="p")
    row = (await fleet.call("list", query="Topic/", preview=True, watching_only=True))["panes"][0]
    assert row["latest"] == {"role": "tool", "text": "pytest", "failed": True, "done": True}
    assert "raw output" not in str(row)
    assert not (await fleet.call("list", session="other", watching_only=True))["panes"]


@pytest.mark.asyncio
async def test_follow_is_passive_and_private_to_the_calling_session(fleet: Fleet) -> None:
    await fleet.register()
    fleet.agent["agent_status"] = "working"
    first = await fleet.call("follow", pane_id="p", settle_seconds=0)
    assert (await fleet.call("follow", pane_id="p", settle_seconds=0))["watch_id"] == first["watch_id"]
    assert not (await fleet.call("list", session="other"))["panes"][0]["watching"]
    second = await fleet.call("follow", pane_id="p", settle_seconds=0, session="other")
    assert first["watch_id"] != second["watch_id"] and len(fleet.jobs) == 2
    assert (await fleet.call("list"))["panes"][0]["watch_id"] == first["watch_id"]
    await fleet.call("follow", pane_id="p", stop_watch_id=second["watch_id"], fail=True)
    fleet.client.snapshot.side_effect = OSError("offline")
    assert not (await fleet.call("follow", pane_id="p", stop_watch_id=first["watch_id"]))["watching"]
    assert await fleet.jobs[0].settled() is None
    fleet.client.snapshot.side_effect = None
    fleet.agent.update(agent_status="done", state_change_seq=4)
    await fleet.svc.refresh_machine("local")
    assert not fleet.svc.watches.active("local")
    assert await fleet.jobs[1].settled() and fleet.jobs[1].session_id == "other"
    assert all(call.args[0] == "pane.read" for call in fleet.client.call.await_args_list)


@pytest.mark.asyncio
async def test_composer_uses_same_address_and_hides_archived_or_exited(fleet: Fleet) -> None:
    await fleet.register()
    target = (await fleet.call("list"))["panes"][0]["mention"]
    _ = fleet.svc.rename_session("local", "p", "检查导航")
    row, = await fleet.svc.mentions()
    assert "@" + row["token"] == target and row["title"] == "检查导航"
    _ = fleet.svc.archive_session("local", "p", True)
    assert not await fleet.svc.mentions()
    _ = fleet.svc.archive_session("local", "p", False)
    fleet.agent["agent_status"] = "exited"
    await fleet.svc.refresh_machine("local")
    assert not await fleet.svc.mentions()
    fleet.client.call.assert_not_awaited()


@pytest.mark.asyncio
async def test_member_context_uses_only_named_cached_agents_in_current_user_input(fleet: Fleet) -> None:
    from plugins.herdr.plugin import mention_context

    def message(text: str, author: str = "user", kind: str = "text") -> Message:
        return Message("m", "s", 0, datetime.now(UTC), author, "conversation", Input((ContentPart(kind, text),)))

    fleet.agent.update(terminal_title="UNTRUSTED", agent_status="working")
    target = "@" + (await fleet.svc.mentions())[0]["token"]
    stale = "@herdr:work:agy-123456789abc"
    current = message(f"看下{target}，还有 {stale} {target}")
    fleet.client.snapshot.reset_mock()
    response = str(mention_context(fleet.svc, (current,), "conversation"))
    assert response.count(target) == 1 and target + " 工作中" in response
    assert stale + " 未确认在场" in response and "UNTRUSTED" not in response
    assert target not in str(mention_context(fleet.svc, (message(stale),), "conversation"))
    assert not mention_context(fleet.svc, (current,), "job:1")
    for later in (message("下一件事"), message(target, "automation"), message(target, kind="metadata"),
                  message(f"me{target} {target}0 @herdr:local:codex-123")):
        assert not mention_context(fleet.svc, (current, later), "conversation")
    reply = Message("r", "s", 1, datetime.now(UTC), "assistant", "conversation",
                    Output((ContentPart("text", target),), "continue"))
    assert not mention_context(fleet.svc, (message("你好"), reply), "conversation")
    fleet.client.snapshot.assert_not_awaited()
    fleet.client.call.assert_not_awaited()


@pytest.mark.asyncio
async def test_recipient_is_resolved_at_invocation_not_during_preparation(fleet: Fleet) -> None:
    await fleet.register()
    target = (await fleet.call("list"))["panes"][0]["mention"]
    fleet.client.snapshot.reset_mock()
    async with fleet.entries["herdr_send"]["open"]({}) as tool:
        args = await tool.prepare({"pane_id": f" {target} ", "text": "hello"})
        assert args["pane_id"] == target and args["machine_id"] == "local"
        fleet.client.snapshot.assert_not_awaited()
        fleet.agent["terminal_id"] = "changed"
        result = await tool.invoke("operation", args)
    assert result.outcome == "error" and "提及已失效" in result.parts[0].value
    fleet.client.snapshot.assert_awaited_once()
    fleet.client.call.assert_not_awaited()


@pytest.mark.asyncio
async def test_mention_matches_current_agent_and_survives_offline_cancellation(fleet: Fleet) -> None:
    await fleet.register()
    fleet.agent["agent_status"] = "working"
    target = (await fleet.call("list"))["panes"][0]["mention"]
    assert target.startswith("@herdr:local:codex-")
    fleet.agent["terminal_title"] = "New task"
    receipt = await fleet.call("follow", pane_id=target)
    assert receipt["watching"] and receipt["pane_id"] == "p"
    conflict = await fleet.call("send", fail=True, machine_id="other", pane_id=target, text="hi")
    assert "不一致" in conflict["error"]
    fleet.client.snapshot.side_effect = OSError("offline")
    await fleet.call("follow", pane_id=target, session="other", stop_watch_id=receipt["watch_id"], fail=True)
    assert not (await fleet.call("follow", pane_id=target, stop_watch_id=receipt["watch_id"]))["watching"]
    fleet.client.snapshot.side_effect = None
    for field in ("terminal_id", "name"):
        previous = fleet.agent.get(field)
        fleet.agent[field] = "replacement"
        stale = await fleet.call("send", fail=True, pane_id=target, text="hi")
        assert "提及已失效" in stale["error"]
        if previous is None:
            del fleet.agent[field]
        else:
            fleet.agent[field] = previous
    assert all(call.args[0] == "pane.read" for call in fleet.client.call.await_args_list)


@pytest.mark.asyncio
async def test_follow_waits_for_new_work_and_surfaces_an_existing_question(fleet: Fleet) -> None:
    await fleet.register()
    await fleet.call("follow", pane_id="p", fail=True, source=False)
    await fleet.call("follow", pane_id="p", done_file="relative", fail=True)
    fleet.agent["agent_status"] = "blocked"
    assert (await fleet.call("follow", pane_id="p"))["approval"]["fingerprint"]
    assert not fleet.jobs
    fleet.agent["agent_status"] = "done"
    fleet.client.call.return_value = {"read": {"text": "idle"}}
    receipt = await fleet.call("follow", pane_id="p", settle_seconds=0)
    fleet.agent.update(agent_status="idle", state_change_seq=4)
    await fleet.svc.refresh_machine("local")
    assert (await fleet.call("list"))["panes"][0]["watch_id"] == receipt["watch_id"]
    fleet.agent.update(agent_status="working", state_change_seq=5)
    await fleet.svc.refresh_machine("local")
    fleet.agent.update(agent_status="blocked", state_change_seq=6)
    await fleet.svc.refresh_machine("local")
    outcome = await fleet.jobs[0].settled()
    assert outcome and "waiting_for_input" in outcome.detail
    fleet.svc.watches.bind(None)
    fleet.agent.update(agent_status="working", state_change_seq=7)
    assert "jobs" in (await fleet.call("follow", pane_id="p", fail=True))["error"]


@pytest.mark.asyncio
@pytest.mark.parametrize("blocked", [True, False])
async def test_spawn(fleet: Fleet, monkeypatch: pytest.MonkeyPatch, blocked: bool) -> None:
    await fleet.register()
    error = await fleet.call("spawn", fail=True, cwd="/test", permission="oops")
    assert "on_request" in error["error"] and "bypass" in error["error"]
    assert "cwd" in (await fleet.call("spawn", fail=True))["error"]
    monkeypatch.setattr(fleet.svc, "ensure_machine_mcp_assets", AsyncMock(return_value=""))
    order: list[str] = []

    def watch(job: JobWatch) -> None:
        assert not fleet.svc._queued_prompts
        order.append("register")
        fleet.jobs.append(job)

    fleet.notices.watch.side_effect = watch

    async def rpc(method: str, params: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        if method == "workspace.create":
            return {"workspace": {"workspace_id": "w"}, "root_pane": {"pane_id": "p"}}
        if method == "agent.start":
            assert "dangerously" not in str(params)
            order.append("start")
            if blocked:
                fleet.agent["agent_status"] = "blocked"
                raise HerdrError("agent_not_ready", "trust")
        if method == "pane.read" and blocked:
            return {"read": {"text": "Allow? (y/n)"}}
        if method == "agent.prompt":
            order.append("send")
        return {}

    fleet.client.call.side_effect = rpc
    receipt = await fleet.call("spawn", cwd="/test", agent_kind="agy", prompt="go")
    assert receipt["watching"] and receipt["watch_id"]
    if blocked:
        assert order == ["start", "register"]
        assert receipt["approval"]["fingerprint"] and fleet.svc._queued_prompts
        assert "herdr_answer" in receipt["note"]
        assert fleet.svc.watches.active("local", "p") is not None
    else:
        assert "无需轮询" in receipt["note"]
        assert order == ["start", "register", "send"]


@pytest.mark.asyncio
async def test_send(fleet: Fleet) -> None:
    await fleet.register()
    for name in ("send", "answer", "read"):
        args: dict[str, Any] = {} if name == "read" else {"text": "hi"}
        err = await fleet.call(name, fail=True, pane_id="gone", **args)
        assert "local/p" in err["suggestions"][0]
    fleet.agent["agent_status"] = "blocked"
    err = await fleet.call("send", fail=True, pane_id="p", text="hi")
    assert err["approval"]["fingerprint"] and not fleet.jobs
    fleet.agent["agent_status"] = "idle"
    ready = {"read": {"text": "› \x1b[2mAsk Codex to do anything\x1b[0m\n─────────"}}
    fleet.client.call.return_value = ready
    receipt = await fleet.call("send", pane_id="p", text="first")
    assert receipt["delivery"] == "direct" and not receipt["watch_reused"]
    assert receipt["baseline_seq"] == 3 and receipt["job_id"] == fleet.jobs[0].job_id

    async def broken(method: str, params: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        if method == "pane.read":
            return ready
        assert len(fleet.jobs) == 2
        assert method == "agent.prompt" and params["target"] == "p" and "working" in params["wait"]["until"]
        raise HerdrError("agent_prompt_stalled", "stalled")

    fleet.client.call.side_effect = broken
    stalled = await fleet.call("send", fail=True, pane_id="p", text="second")
    assert stalled["code"] == "agent_prompt_stalled" and "重复" in stalled["error"]
    assert await fleet.jobs[0].settled() is None and await fleet.jobs[1].settled() is None
    fleet.client.call.side_effect = None
    fleet.ctx.borrow.side_effect = lambda key: nullcontext(None)
    receipt = await fleet.call("send", pane_id="p", text="third")
    assert not receipt["watching"] and receipt["notice"] == "jobs plugin unavailable"
    assert not (await fleet.call("send", pane_id="p", text="fourth", source=False))["watching"]


@pytest.mark.asyncio
async def test_busy_and_draft_rejection_keep_an_existing_watch(fleet: Fleet) -> None:
    await fleet.register()
    fleet.agent["agent_status"] = "working"
    watch = await fleet.call("follow", pane_id="p")
    busy = await fleet.call("send", pane_id="p", text="next", fail=True)
    assert busy["code"] == "agent_busy" and "herdr_follow" in busy["error"]
    fleet.agent["agent_status"] = "idle"
    # 等待锁期间，同一终端里换了一个相同类型的 Agent。
    original = fleet.client.snapshot.return_value
    fleet.client.snapshot.side_effect = [original, {**original, "agents": [{**fleet.agent, "name": "other"}]}]
    changed = await fleet.call("send", pane_id="p", text="next", fail=True)
    assert changed["code"] == "pane_changed"
    fleet.client.snapshot.side_effect = None
    for draft in ("› Explain draft", "› /model", "› \nsecond line", "Select Model\n› 1. Choose"):
        fleet.client.call.return_value = {"read": {"text": draft + "\n─────────"}}
        error = await fleet.call("send", pane_id="p", text="next", fail=True)
        assert error["code"] == "input_in_use"
    assert (await fleet.call("list"))["panes"][0]["watch_id"] == watch["watch_id"]
    assert all(c.args[0] == "pane.read" for c in fleet.client.call.await_args_list)


@pytest.mark.asyncio
@pytest.mark.parametrize("notify", [True, False])
async def test_working_send_preserves_watch_and_done_file(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch, notify: bool,
) -> None:
    await fleet.register()
    monkeypatch.setattr("plugins.herdr.delivery._SETTLE", 0)
    fleet.agent.update(agent_status="working", terminal_id="term", agent="codex")
    fleet.client.file_mtime.return_value = 10
    peer = await fleet.call("follow", pane_id="p", session="peer", done_file="/other")
    sent = []

    async def rpc(method: str, params: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        if method == "agent.get":
            return {"agent": fleet.agent}
        if method == "pane.read":
            return {"read": {"text": "› \n\n  ? for shortcuts"}}
        assert fleet.svc.watches.active("local", "p", session_id="session")
        sent.append(method)
        if len(sent) > 2:
            raise HerdrError("timeout", "timeout")
        return {}

    fleet.client.call.side_effect = rpc
    original = await fleet.call("send", pane_id="p", when_busy="queue", text="go", done_file="/done", settle_seconds=0)
    assert original["watching"] and not original["watch_reused"] and original["delivery"] == "queue"
    watch = fleet.svc.watches.records[original["watch_id"]]
    fleet.client.file_mtime.return_value = 20
    send: dict[str, Any] = {"pane_id": "p", "text": "correction", "when_busy": "steer"}
    conflict = await fleet.call("send", fail=True, done_file="/new", **send)
    assert "done_file" in conflict["error"] and sent == ["agent.send_keys"]
    receipt = await fleet.call("send", notify=notify, **send)
    assert receipt["delivery"] == "steer" and receipt["watching"] and receipt["watch_reused"]
    assert receipt["watch_id"] == original["watch_id"] and receipt["job_id"] == original["job_id"]
    await fleet.call("send", fail=True, **send)
    assert len(fleet.jobs) == 2 and sent == ["agent.send_keys", "agent.prompt", "agent.prompt"]
    assert watch.done_file_mtime_ms == 10 and watch.done_file == "/done" and watch.settle_seconds == 0
    assert watch.state == "watching"
    fleet.agent.update(agent_status="done", state_change_seq=4)
    await fleet.svc.refresh_machine("local")
    assert watch.state == "settled" and await asyncio.wait_for(fleet.jobs[1].settled(), 1)
    assert fleet.svc.watches.records[peer["watch_id"]].state == "watching"


@pytest.mark.asyncio
async def test_watch_replaced_while_sampling_cannot_be_cancelled_by_a_stale_send(fleet: Fleet) -> None:
    await fleet.register()
    fleet.agent.update(agent_status="working", terminal_id="term", agent="codex")
    await fleet.call("follow", pane_id="p", done_file="/done")

    async def rpc(method: str, params: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        if method == "agent.get":
            return {"agent": fleet.agent}
        assert method == "pane.read"
        fleet.svc.watches.start("session", fleet.svc.pane_meta("local", "p") or {}, done_file="/new")
        return {"read": {"text": "› \n\n  ? for shortcuts"}}

    fleet.client.call.side_effect = rpc
    error = await fleet.call("send", fail=True, pane_id="p", text="test", when_busy="steer")
    assert "原监听已变化" in error["error"]
    current = fleet.svc.watches.active("local", "p")
    assert current and current.done_file == "/new"


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["steer", "queue"])
async def test_busy_mode_rejects_blocked_shell_and_unsupported_agent(fleet: Fleet, mode: str) -> None:
    await fleet.register()
    send: dict[str, Any] = {"pane_id": "p", "text": "do this", "when_busy": mode}
    fleet.agent["agent_status"] = "blocked"
    assert "herdr_answer" in (await fleet.call("send", fail=True, **send))["error"]
    fleet.agent["agent_status"] = "working"
    for agent in ("", "opencode"):
        fleet.client.snapshot.return_value["panes"][0]["agent"] = agent
        assert (await fleet.call("send", fail=True, **send))["code"] in ("no_agent", "unsupported_agent")
    assert not fleet.jobs and all(c.args[0] == "pane.read" for c in fleet.client.call.await_args_list)


@pytest.mark.asyncio
async def test_read(fleet: Fleet, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    await fleet.register()
    fleet.svc._pane_settings["local/p"] = {"permission": "plan", "model": "before"}
    fleet.client.call.return_value = {"read": {"text": "› \n─────────"}}
    await fleet.call("send", pane_id="p", text="go", done_file=str(tmp_path / "absent"))
    fleet.client.call.return_value = {"read": {"text": "Allow? (y/n)"}}
    fleet.agent["state_change_seq"] = 5
    chat = AsyncMock(
        return_value={
            "items": [{"kind": "user", "text": "old"}, {"kind": "assistant", "text": "latest"}],
            "settings": {"model": "sol", "effort": "low", "speed": "fast", "cwd": "internal"},
            "offset": 17,
            "has_older": True,
        }
    )
    monkeypatch.setattr(fleet.svc, "get_chat", chat)
    data = await fleet.call("read", pane_id="p", limit=1)
    assert (data["model"], data["effort"], data["speed"], data["permission"]) == ("sol", "low", "fast", "plan")
    assert "cwd" not in data
    assert data["items"] == [{"role": "assistant", "text": "latest"}] and data["next_offset"] == 17
    assert data["waiting_for_done_file"] and data["watching"] and chat.await_args_list[-1].kwargs["mode"] == "tail"
    await fleet.call("read", pane_id="p", offset=17)
    assert chat.await_args_list[-1].kwargs["mode"] == "since" and chat.await_args_list[-1].kwargs["from_offset"] == 17
    fleet.agent["agent_status"] = "blocked"
    monkeypatch.setattr(fleet.svc, "read_screen", AsyncMock(return_value={"text": "a" * 900 + "\033[31mend\033[0m  "}))
    data = await fleet.call("read", pane_id="p", mode="screen", max_chars=500)
    assert data["permission"] == "plan"
    assert data["text"] == "a" * 497 + "end" and data["truncated"] and data["approval"]["fingerprint"]
    long_msg = "SUMMARY_HEAD " + ("x" * 1000) + " TAIL_END"
    chat.return_value = {"items": [{"kind": "assistant", "text": long_msg}], "offset": 20, "has_older": False, "settings": {}}
    clipped = await fleet.call("read", pane_id="p", max_chars=500)
    assert clipped["truncated"] and clipped["items"][0]["text"].startswith("SUMMARY_HEAD")
    assert clipped["items"][0]["text"].endswith("TAIL_END") and "已截断" in clipped["items"][0]["text"]


_TRUST = "Trust this folder?\n› 1. Trust and continue\n  2. Exit\nenter continue · esc back"
_IDLE = "› Ask Codex to do anything\n\n? for shortcuts"


@pytest.mark.asyncio
@pytest.mark.parametrize("ready", ["idle", "done"])
async def test_startup_waits_for_readiness_and_sends_once(
    fleet: Fleet, monkeypatch: pytest.MonkeyPatch, ready: str,
) -> None:
    await fleet.register()
    monkeypatch.setattr(fleet.svc, "ensure_machine_mcp_assets", AsyncMock(return_value=""))
    fleet.agent.update(agent_status="blocked")
    prompts = []
    entered = asyncio.Event()
    release = asyncio.Event()
    screen = _TRUST

    async def rpc(method: str, params: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        if method == "workspace.create":
            return {"workspace": {"workspace_id": "w"}, "root_pane": {"pane_id": "p"}}
        if method == "agent.start":
            fleet.agent["name"] = params["name"]
            raise HerdrError("agent_not_ready", "trust")
        if method == "pane.read":
            return {"read": {"text": screen}}
        if method == "pane.send_keys":
            fleet.agent.update(agent_status="working")
            entered.set()
        if method == "agent.prompt":
            assert screen == _IDLE and not fleet.agent["launch_pending"]
            prompts.append(params)
            await release.wait()
            fleet.agent.update(agent_status="working", state_change_seq=4)
        return {}

    fleet.client.call.side_effect = rpc
    created = await fleet.call("spawn", cwd="/test", prompt="run", settle_seconds=0)
    assert created["blocked_on_start"]
    async with asyncio.timeout(6):
        task = asyncio.create_task(fleet.call(
            "answer", pane_id="p", option=1, expected_fingerprint=created["approval"]["fingerprint"],
            settle_seconds=0, done_file="/done" if ready == "done" else "",
        ))
        await entered.wait()
        screen = "Starting Codex"
        if ready == "done":
            await asyncio.sleep(2)  # Codex startup outlasts the old 1.8 s check.
        fleet.agent.update(agent_status=ready, launch_pending=True)
        await fleet.svc.refresh_machine("local")
        fleet.agent.update(launch_pending=False)
        screen = "Waiting for startup · esc cancel"
        await fleet.svc.refresh_machine("local")
        assert not prompts and not task.done()
        screen = _IDLE
        await asyncio.gather(*(fleet.svc.refresh_machine("local") for _ in range(3)))
        while not prompts:
            await asyncio.sleep(0.01)
        await fleet.svc.refresh_machine("local")
        watch = fleet.svc.watches.active("local", "p")
        assert watch and not watch.waiting_for_done_file
        release.set()
        receipt = await task
    assert receipt["watching"] and receipt["queued_prompt_sent"] and receipt["status"] == "working"
    fleet.agent.update(agent_status="done", state_change_seq=5)
    fleet.client.file_mtime.return_value = 123
    await fleet.svc.refresh_machine("local")
    assert watch.state == "settled" and watch.outcome_status == "completed"
    assert prompts == [{"target": created["agent_name"], "text": "run"}]
    assert not fleet.svc._queued_prompts


@pytest.mark.asyncio
async def test_second_startup_approval_keeps_prompt_until_answered(fleet: Fleet) -> None:
    await fleet.register()
    fleet.agent.update(agent_status="blocked")
    fleet.svc._queued_prompts["local/p"] = ("run", ["/img"], "agent")
    screens = iter(["Enable mode?\n› 1. Yes\n  2. No\nenter confirm", _IDLE])
    screen = _TRUST
    prompts = []

    async def rpc(method: str, params: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        nonlocal screen
        if method == "pane.send_keys":
            screen = next(screens)
            fleet.agent.update(agent_status="done")  # the second dialog is only visible on screen
        if method == "agent.prompt":
            prompts.append(params["text"])
        return {"read": {"text": screen}}

    fleet.client.call.side_effect = rpc
    first = await fleet.call("answer", pane_id="p", option=1, done_file="/done")
    assert not first["queued_prompt_sent"] and first["status"] == "blocked"
    assert "Enable mode?" in first["approval"]["question"]
    assert not prompts and fleet.svc._queued_prompts
    second = await fleet.call("answer", pane_id="p", option=1, expected_fingerprint=first["approval"]["fingerprint"])
    assert second["queued_prompt_sent"] and len(prompts) == 1
    assert "run" in prompts[0] and "/img" in prompts[0]


@pytest.mark.asyncio
async def test_startup_timeout_revokes_queue_and_done_file_watch(fleet: Fleet, monkeypatch: pytest.MonkeyPatch) -> None:
    await fleet.register()
    monkeypatch.setattr("plugins.herdr.service._STARTUP_TIMEOUT", 0)
    fleet.agent.update(agent_status="blocked")
    fleet.svc._queued_prompts["local/p"] = ("run", None, "agent")

    async def rpc(method: str, params: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        if method == "pane.send_keys":
            fleet.agent.update(agent_status="working")
        return {"read": {"text": _TRUST if fleet.agent["agent_status"] == "blocked" else ""}}

    fleet.client.call.side_effect = rpc
    result = await fleet.call("answer", pane_id="p", option=1, done_file="/done", fail=True)
    assert result["code"] == "startup_timeout" and not result["ok"] and not result["queued_prompt_sent"]
    assert not result["watching"] and not fleet.svc.watches.active("local")
    assert not fleet.svc._queued_prompts
    fleet.agent.update(agent_status="idle")
    await fleet.svc.refresh_machine("local")
    assert not fleet.svc._pending_drain_tasks


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["shell", "replaced", "exited", "missing", "rpc_lost", "not_ready", "ready"])
async def test_refresh_rechecks_original_agent_and_never_pastes_into_shell(fleet: Fleet, change: str) -> None:
    await fleet.register()
    fleet.agent.update(agent_status="blocked")
    await fleet.svc.refresh_machine("local")
    watch = fleet.svc.watches.start(
        "session", fleet.svc.pane_meta("local", "p") or {}, done_file="/done", answering=True,
    )
    assert watch
    fleet.agent.update(agent_status="idle")
    fleet.svc._queued_prompts["local/p"] = ("run", None, "agent")
    snapshot = fleet.client.snapshot.return_value
    attempts = 0

    async def rpc(method: str, params: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        nonlocal attempts
        if method == "agent.prompt":
            attempts += 1
            if change == "rpc_lost":
                raise HerdrError("not_found", "not an active named agent")
            if change == "not_ready" and attempts == 1:
                raise HerdrError("agent_not_ready", "still starting")
        return {"read": {"text": _IDLE}}

    fleet.client.call.side_effect = rpc
    async with fleet.svc._pane_locks.setdefault("local/p", asyncio.Lock()):
        await fleet.svc.refresh_machine("local", broadcast=False)
        drain = fleet.svc._pending_drain_tasks["local/p"]
        if change == "shell":
            snapshot["panes"][0]["agent"] = ""
            snapshot["agents"].clear()
        elif change == "exited":
            fleet.agent.update(exited=True)
        elif change == "replaced":
            fleet.agent.update(name="other")
        elif change == "missing":
            snapshot["panes"].clear()
    await drain
    for _ in range(2):
        await fleet.svc.refresh_machine("local")
        await asyncio.gather(*fleet.svc._pending_drain_tasks.values())
    assert attempts == {"ready": 1, "not_ready": 2, "rpc_lost": 1}.get(change, 0)
    if change in ("ready", "not_ready"):
        assert watch.state == "watching" and watch.waiting_for_done_file
    else:
        assert watch.state == "settled" and watch.outcome_status == "failed"
    assert not fleet.svc._queued_prompts
    assert all(c.args[0] in ("pane.read", "agent.prompt") for c in fleet.client.call.await_args_list)


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [True, False])
async def test_already_resolved_startup_sends_no_extra_keys(fleet: Fleet, cancel: bool) -> None:
    await fleet.register()
    fleet.agent.update(agent_status="blocked")
    fleet.svc._queued_prompts["local/p"] = ("run", None, "agent")
    fleet.client.call.return_value = {"read": {"text": _IDLE}}
    result = await fleet.svc.answer_blocked("local", "p", cancel=cancel, option=None if cancel else 1)
    assert result["ok"] and not fleet.svc._queued_prompts
    assert [c.args[0] for c in fleet.client.call.await_args_list if c.args[0] != "pane.read"] == (
        [] if cancel else ["agent.prompt"]
    )


@pytest.mark.asyncio
async def test_answer(fleet: Fleet, monkeypatch: pytest.MonkeyPatch) -> None:
    await fleet.register()
    kwargs: dict[str, Any]
    for kwargs in (
        {}, {"keys": []}, {"keys": ["enter"], "option": 1}, {"cancel": True, "text": "a"},
        {"options": [1]}, {"options": [True], "expected_fingerprint": "abc"},
        {"options": [1], "option": 2, "expected_fingerprint": "abc"},
    ):
        await fleet.call("answer", fail=True, pane_id="p", **kwargs)
    fleet.agent["agent_status"] = "blocked"
    def submit(*_args: Any, **kwargs: Any) -> dict[str, bool]:
        if kwargs["before_answer"]:
            kwargs["before_answer"]()
        return {"ok": True}

    answer = AsyncMock(side_effect=submit)
    monkeypatch.setattr(fleet.svc, "answer_blocked", answer)
    fields: dict[str, Any]
    for fields in ({"option": 1}, {"options": [1, 3]}, {"text": "custom"}, {"cancel": True}):
        receipt = await fleet.call("answer", pane_id="p", expected_fingerprint="abc", **fields)
        assert receipt["watching"] == ("cancel" not in fields)
        assert receipt["status"] == "blocked" and receipt["approval"]["fingerprint"]
        assert answer.await_args_list[-1].kwargs["expected_fingerprint"] == "abc"
        assert fields.items() <= answer.await_args_list[-1].kwargs.items()
    assert not (await fleet.call("answer", pane_id="p", keys=["ctrl+c"]))["watching"]
    assert any(c.args[0] == "pane.send_keys" for c in fleet.client.call.await_args_list)
    assert (await fleet.call("answer", pane_id="p", keys=["enter"], notify=True))["watching"]


@pytest.mark.asyncio
async def test_first_receipt_only_lists_pending_peers_in_its_own_session(fleet: Fleet, tmp_path: Path) -> None:
    await fleet.register()
    snap = fleet.client.snapshot.return_value
    for pid in ("q", "other"):
        snap["panes"].append({"pane_id": pid, "tab_id": "t", "agent": "codex", "terminal_id": "term-" + pid})
        snap["agents"].append({"pane_id": pid, "agent_status": "working", "state_change_seq": 3, "name": pid})
    log = tmp_path / "rollout.jsonl"
    log.touch()
    snap["panes"][0]["agent_session"] = {"kind": "path", "value": str(log)}
    fleet.agent["agent_status"] = "working"
    first = await fleet.call("follow", pane_id="p", settle_seconds=0)
    second = await fleet.call("follow", pane_id="q")
    await fleet.call("follow", pane_id="other", session="private")
    log.write_text(json.dumps({"type": "response_item", "payload": {
        "type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "first"}],
    }}) + "\n", encoding="utf-8")
    fleet.agent.update(agent_status="done", state_change_seq=4)
    await fleet.svc.refresh_machine("local")
    result = await fleet.call("read", pane_id="p", watch_id=first["watch_id"])
    assert result["items"] == [{"role": "assistant", "text": "first"}]
    assert result["still_watching"] == [{"machine_id": "local", "pane_id": "q", "agent": "codex"}]
    wid = second["watch_id"]
    assert wid not in str(result)
    assert (await fleet.call("read", pane_id="q", watch_id=wid, fail=True))["code"] == "watch_not_settled"
    await fleet.call("follow", pane_id="q", stop_watch_id=wid)
    assert (await fleet.call("read", pane_id="q", watch_id=wid, fail=True))["code"] == "watch_cancelled"
    assert "still_watching" not in await fleet.call("read", pane_id="p", watch_id=first["watch_id"])


@pytest.mark.asyncio
async def test_watch_result_is_bounded_to_the_original_session_and_interval(
    fleet: Fleet, tmp_path: Path,
) -> None:
    await fleet.register()
    log = tmp_path / "rollout.jsonl"

    def row(text: str) -> str:
        return json.dumps({"type": "response_item", "payload": {
            "type": "message", "role": "assistant", "content": [{"type": "output_text", "text": text}],
        }}) + "\n"

    log.write_text(row("previous"), encoding="utf-8")
    pane = fleet.client.snapshot.return_value["panes"][0]
    pane["agent_session"] = {"kind": "path", "value": str(log)}
    fleet.client.call.return_value = {"read": {"text": "› \n─────────"}}
    receipt = await fleet.call("send", pane_id="p", text="go", settle_seconds=0)
    wid = receipt["watch_id"]
    assert receipt["chat_offset"] == log.stat().st_size
    assert (await fleet.call("read", pane_id="p", watch_id=wid, fail=True))["code"] == "watch_not_settled"
    log.write_text(row("previous") + row("本次内容"), encoding="utf-8")
    fleet.agent.update(agent_status="done", state_change_seq=5)
    await fleet.svc.refresh_machine("local")
    assert await fleet.jobs[0].settled() and wid in fleet.jobs[0].collect_hint
    await fleet.jobs[0].acknowledged()
    log.write_text(row("previous") + row("本次内容") + row("later"), encoding="utf-8")

    # 仅凭保存的监听重启，冷读不能依赖之前打开过 UI。
    fleet.svc = HerdrService(tmp_path)
    fleet.svc._clients["local"] = fleet.client
    fleet.ctx.require.reset_mock()
    await fleet.register()
    result = await fleet.call("read", pane_id="p", watch_id=wid)
    assert "model" not in result and "permission" not in result
    assert result["items"] == [{"role": "assistant", "text": "本次内容"}]
    assert not result["has_older"] and result["next_offset"] < log.stat().st_size
    assert (await fleet.call("read", session="other", pane_id="p", watch_id=wid, fail=True))["code"] == "watch_not_found"
    await fleet.call("read", pane_id="p", watch_id=wid, offset=1, fail=True)
    await fleet.call("read", pane_id="p", watch_id=wid, mode="screen", fail=True)
    assert "本次内容" not in (tmp_path / "watches.json").read_text(encoding="utf-8")
    log.write_text(row("previous") + row("其他内容") + row("later"), encoding="utf-8")
    assert (await fleet.call("read", pane_id="p", watch_id=wid, fail=True))["code"] == "result_unavailable"
    log.write_text(row("rewound"), encoding="utf-8")
    assert (await fleet.call("read", pane_id="p", watch_id=wid, fail=True))["code"] == "result_unavailable"


@pytest.mark.asyncio
@pytest.mark.parametrize("echoed", [True, False])
async def test_first_send_before_rollout_creation_requires_the_matching_user_message(
    fleet: Fleet, tmp_path: Path, echoed: bool,
) -> None:
    await fleet.register()
    log = tmp_path / "new.jsonl"
    fleet.client.snapshot.return_value["panes"][0]["agent_session"] = {"kind": "path", "value": str(log)}
    fleet.client.call.return_value = {"read": {"text": "› \n─────────"}}
    receipt = await fleet.call("send", pane_id="p", text="first request", settle_seconds=0)
    with log.open("w", encoding="utf-8") as f:
        for role, text in [("assistant", "older"), ("user", "first request" if echoed else "another"), ("assistant", "ok")]:
            f.write(json.dumps({"type": "response_item", "payload": {
                "type": "message", "role": role, "content": [{"type": "output_text", "text": text}],
            }}) + "\n")
    fleet.agent.update(agent_status="done", state_change_seq=5)
    result = await fleet.call("read", pane_id="p", watch_id=receipt["watch_id"], fail=not echoed)
    if echoed:
        assert [x["text"] for x in result["items"]] == ["first request", "ok"]
    else:
        assert result["code"] == "result_unavailable"


@pytest.mark.asyncio
async def test_remote_file(fleet: Fleet, monkeypatch: pytest.MonkeyPatch) -> None:
    await fleet.register()
    fleet.client.call.return_value = {"read": {"text": "› \n─────────"}}
    remote = RemoteHerdrClient(MachineConfig("ssh", "ssh", "ssh", "test"))
    request = AsyncMock(side_effect=[{"mtime_ms": 9}, {"mtime_ms": 9}, {"mtime_ms": 12}])
    monkeypatch.setattr(remote, "_request", request)
    monkeypatch.setattr(remote, "locate_transcript", AsyncMock(return_value=None))
    monkeypatch.setattr(remote, "snapshot", fleet.client.snapshot)
    monkeypatch.setattr(remote, "call", fleet.client.call)
    fleet.svc.registry.upsert({"id": "ssh", "label": "ssh", "ssh_target": "test"})
    fleet.svc._clients["ssh"] = remote
    data = await fleet.call(
        "send", machine_id="ssh", pane_id="p", text="hi", done_file="/remote/flag", settle_seconds=0
    )
    assert data["watching"] and fleet.svc.watches.active("ssh")
    request.assert_awaited_with("file_stat", {"path": "/remote/flag"}, timeout=3.0)
    await fleet.svc.refresh_machine("ssh")
    assert not fleet.svc.watches.active("ssh")


@pytest.mark.asyncio
async def test_rejected_answer_preserves_active_watch_and_sends_no_keys(fleet: Fleet) -> None:
    await fleet.register()
    fleet.agent["agent_status"] = "blocked"
    receipt = await fleet.call("answer", pane_id="p", keys=["enter"], notify=True, settle_seconds=0)
    original = fleet.svc.watches.records[receipt["watch_id"]]
    assert original.state == "watching"
    fleet.client.call.reset_mock()
    error = await fleet.call("answer", fail=True, pane_id="p", option=1, expected_fingerprint="expired")
    assert "变化" in error["error"]
    await fleet.call("answer", fail=True, pane_id="p", option=77)
    assert len(fleet.jobs) == 1 and original.state == "watching"
    fleet.agent.update(agent_status="done", state_change_seq=5)
    _ = await fleet.svc.refresh_machine("local")
    assert await fleet.jobs[0].settled()
    assert all(c.args[0] == "pane.read" for c in fleet.client.call.await_args_list)


@pytest.mark.asyncio
async def test_model_discovery_preserves_target_capabilities_and_failure(fleet: Fleet) -> None:
    await fleet.register()
    model = {"id": "gpt-sol", "label": "Test Sol", "speeds": ["fast"], "efforts": ["medium"]}
    fleet.client.model_catalog = AsyncMock(return_value={
        "state": "ready", "models": [model, {"id": "other", "label": "Other"}],
    })
    result = await fleet.call("models", agent_kind="codex", query="TEST SOL", refresh=True)
    assert result["models"] == [model]
    assert len((await fleet.call("models", agent_kind="codex"))["models"]) == 2
    fleet.client.model_catalog.assert_awaited_once_with("codex")
    fleet.client.model_catalog.return_value = {"state": "login_required", "models": []}
    assert (await fleet.call("models", agent_kind="codex", refresh=True))["state"] == "login_required"
    fleet.client.call.assert_not_awaited()
    assert not fleet.jobs


@pytest.mark.asyncio
async def test_configure_never_queues_or_silently_restarts(fleet: Fleet, monkeypatch: pytest.MonkeyPatch) -> None:
    await fleet.register()
    switch = AsyncMock(return_value={"model": "sol", "effort": "high"})
    restart = AsyncMock(return_value={"ok": True, "speed": "fast"})
    monkeypatch.setattr(fleet.svc, "set_session_model", switch)
    monkeypatch.setattr(fleet.svc, "restart_session", restart)
    await fleet.call("configure", pane_id="p", agent_kind="codex", speed="fast", fail=True)
    await fleet.call("configure", pane_id="p", agent_kind="agy", model="hydrogen", fail=True)
    await fleet.call("configure", pane_id="p", agent_kind="codex", model="sol", speed="fast", allow_restart=True, fail=True)
    switch.assert_not_awaited()
    restart.assert_not_awaited()
    await fleet.call("configure", pane_id="p", agent_kind="codex", effort="high")
    switch.assert_awaited_once_with("local", "p", "", "high", queue_if_busy=False, expected_agent="codex")
    await fleet.call("configure", pane_id="p", agent_kind="codex", speed="fast", allow_restart=True)
    restart.assert_awaited_once_with("local", "p", speed="fast")
    assert not fleet.jobs


@pytest.mark.asyncio
async def test_configure_rechecks_agent_and_busy_state_inside_pane_lock(fleet: Fleet, monkeypatch: pytest.MonkeyPatch) -> None:
    await fleet.register()
    pane = {"agent": "agy", "agent_status": "idle"}
    monkeypatch.setattr(fleet.svc, "_fetch_live_pane", AsyncMock(return_value=pane))
    for agent, status, code in [("agy", "idle", "pane_changed"), ("codex", "working", "agent_busy"), ("codex", "done", "bad_request")]:
        pane.update(agent=agent, agent_status=status)
        result = await fleet.call("configure", pane_id="p", agent_kind="codex", effort="high", fail=True)
        assert result["code"] == code
    fleet.client.call.assert_not_awaited()
    assert not fleet.svc._pending_model_switches


@pytest.mark.asyncio
async def test_list_includes_resource_summary_and_cleanup_hints(fleet: Fleet, monkeypatch: pytest.MonkeyPatch) -> None:
    await fleet.register()
    fleet.client.snapshot.return_value = {
        "workspaces": [{"workspace_id": "w1", "label": "demo", "cwd": "/tmp/demo"}],
        "tabs": [{"tab_id": "t1", "workspace_id": "w1", "label": "tab"}],
        "panes": [
            {"pane_id": "p_done_old", "tab_id": "t1", "agent": "codex", "agent_status": "done", "cwd": "/tmp/demo", "terminal_id": "t1"},
            {"pane_id": "p_deleted", "tab_id": "t1", "agent": "codex", "agent_status": "idle", "cwd": "/tmp/gone (deleted)", "terminal_id": "t2"},
            {"pane_id": "p_idle_bg", "tab_id": "t1", "agent": "codex", "agent_status": "idle", "cwd": "/tmp/demo", "terminal_id": "t3"},
            {"pane_id": "p_idle_quiet", "tab_id": "t1", "agent": "codex", "agent_status": "idle", "cwd": "/tmp/demo", "terminal_id": "t4"},
        ],
        "agents": [
            {"pane_id": "p_done_old", "agent": "codex", "name": "c1", "agent_status": "done", "terminal_id": "t1"},
            {"pane_id": "p_deleted", "agent": "codex", "name": "c2", "agent_status": "idle", "terminal_id": "t2"},
            {"pane_id": "p_idle_bg", "agent": "codex", "name": "c3", "agent_status": "idle", "terminal_id": "t3"},
            {"pane_id": "p_idle_quiet", "agent": "codex", "name": "c4", "agent_status": "idle", "terminal_id": "t4"},
        ],
    }
    monkeypatch.setattr(
        fleet.svc,
        "proc_stats",
        AsyncMock(
            return_value={
                "memory": {"mem_total_gib": 31.0, "mem_avail_gib": 2.5},
                "panes": {
                    "p_done_old": {"rss_mb": 300.0, "swap_mb": 100.0, "proc_count": 2, "age_hours": 10.0},
                    "p_deleted": {"rss_mb": 200.0, "swap_mb": 0.0, "proc_count": 2, "age_hours": 1.0},
                    "p_idle_bg": {"rss_mb": 500.0, "swap_mb": 0.0, "proc_count": 3, "age_hours": 12.0, "bg_children": ["python3"]},
                    "p_idle_quiet": {"rss_mb": 150.0, "swap_mb": 0.0, "proc_count": 2, "age_hours": 8.0},
                },
            }
        ),
    )

    res = await fleet.call("list", refresh=True)
    m = res["machines"][0]
    assert m["resources"]["panes_total"] == 4
    assert m["resources"]["stale_count"] == 2
    assert m["resources"]["idle_bg_count"] == 1
    assert m["resources"]["idle_quiet_count"] == 1
    assert m["resources"]["mem_avail_gib"] == 2.5
    assert "stale 2" in res["cleanup_note"]

    by_id = {p["pane_id"]: p for p in res["panes"]}
    assert by_id["p_done_old"]["cleanup_hint"] == "stale"
    assert by_id["p_deleted"]["cleanup_hint"] == "stale"
    assert by_id["p_idle_bg"]["cleanup_hint"] == "idle(bg)"
    assert by_id["p_idle_quiet"]["cleanup_hint"] == "idle(quiet)"


@pytest.mark.asyncio
async def test_close_skips_busy_watching_and_bg_children_unless_forced(fleet: Fleet, monkeypatch: pytest.MonkeyPatch) -> None:
    await fleet.register()
    fleet.client.snapshot.return_value = {
        "workspaces": [{"workspace_id": "w1", "label": "demo", "cwd": "/tmp/demo"}],
        "tabs": [{"tab_id": "t1", "workspace_id": "w1", "label": "tab"}],
        "panes": [
            {"pane_id": "p_done", "tab_id": "t1", "agent": "codex", "agent_status": "done", "cwd": "/tmp/demo", "terminal_id": "t1"},
            {"pane_id": "p_work", "tab_id": "t1", "agent": "codex", "agent_status": "working", "cwd": "/tmp/demo", "terminal_id": "t2"},
            {"pane_id": "p_bg", "tab_id": "t1", "agent": "codex", "agent_status": "idle", "cwd": "/tmp/demo", "terminal_id": "t3"},
        ],
        "agents": [
            {"pane_id": "p_done", "agent": "codex", "name": "c1", "agent_status": "done", "terminal_id": "t1"},
            {"pane_id": "p_work", "agent": "codex", "name": "c2", "agent_status": "working", "terminal_id": "t2"},
            {"pane_id": "p_bg", "agent": "codex", "name": "c3", "agent_status": "idle", "terminal_id": "t3"},
        ],
    }
    monkeypatch.setattr(
        fleet.svc,
        "proc_stats",
        AsyncMock(
            return_value={
                "memory": {},
                "panes": {
                    "p_bg": {"rss_mb": 400.0, "swap_mb": 0.0, "proc_count": 3, "age_hours": 1.0, "bg_children": ["python3"]},
                },
            }
        ),
    )

    res = await fleet.call("close", machine_id="local", pane_ids=["p_done", "p_work", "p_bg", "p_missing"])
    assert res["closed"] == ["p_done"]
    skipped = {item["pane_id"]: item["reason"] for item in res["skipped"]}
    assert "working" in skipped["p_work"]
    assert "python3" in skipped["p_bg"]
    assert "未找到" in skipped["p_missing"]
    fleet.client.call.assert_any_await("pane.close", {"pane_id": "p_done"}, timeout=8.0)

    fleet.client.call.reset_mock()
    res_forced = await fleet.call("close", machine_id="local", pane_ids=["p_bg"], force=True)
    assert res_forced["closed"] == ["p_bg"]
    fleet.client.call.assert_any_await("pane.close", {"pane_id": "p_bg"}, timeout=8.0)


@pytest.mark.asyncio
async def test_agent_tail_offset_preview_and_sealed_giant(fleet: Fleet, tmp_path: Path) -> None:
    await fleet.register()
    log = tmp_path / "rollout.jsonl"
    pane = fleet.client.snapshot.return_value["panes"][0]
    pane["agent_session"] = {"kind": "path", "value": str(log)}
    fleet.client.task_inputs = LocalHerdrClient(fleet.client.machine).task_inputs
    fleet.agent.update(agent_status="working")

    def row(**payload: Any) -> bytes:
        return json.dumps({"type": "response_item", "payload": payload}).encode() + b"\n"

    def message(text: str, role: str = "assistant") -> bytes:
        return row(type="message", role=role, content=[{"type": "output_text", "text": text}])

    log.write_bytes(message("previous"))
    args: dict[str, Any] = {"machine_id": "local", "pane_id": "p", "mode": "chat", "limit": 15, "max_chars": 16000}
    watch = await fleet.call("follow", pane_id="p", settle_seconds=0)
    with log.open("ab") as stream:
        stream.write(message("task", "user") + row(type="function_call", name="read", arguments="{}", call_id="c"))
    pending = await fleet.call("read", **args)
    assert not pending["items"][-1]["done"]
    with log.open("ab") as stream:
        stream.write(b'{"type":"compacted","payload":{"message":"')
        for _ in range(18):
            stream.write(b"x" * 1048576)
        stream.write(b'"}}\n')
        edge = stream.tell()
        stream.write(row(type="function_call_output", call_id="c", output="start" + "x" * 70000 + "end", is_error=True))
        stream.write(message("done"))
    fleet.agent.update(agent_status="done", state_change_seq=4)
    await fleet.svc.refresh_machine("local")
    sealed = log.stat().st_size
    tail = await fleet.call("read", **args, include_tool_results=True)
    assert tail["next_offset"] == sealed and tail["truncated"]
    tool, = [r for r in tail["items"] if r["role"] == "tool"]
    assert tool["done"] and tool["failed"] and tool["result_truncated"]
    assert tool["result"].startswith("start") and tool["result"].endswith("end")
    assert len(tool["result"]) <= 1200
    assert all("steps" not in item for item in tail["items"])
    assert tail["items"][-1]["text"] == "done"
    assert not fleet.svc._chat_tails and all(not key.endswith(":gui") for key in fleet.svc._pending_tools)
    page = await fleet.call("read", **args, offset=pending["next_offset"])
    assert page["next_offset"] == edge and page["items"][0]["role"] == "notice"
    fleet.svc._pending_tools.clear()
    more = await fleet.call("read", **args, offset=edge, include_tool_results=True)
    assert more["items"] == [tool, {"role": "assistant", "text": "done"}]
    preview = (await fleet.call("list", preview=True))["panes"][0]
    assert preview["task"] == "task" and preview["latest"]["text"] == "done"
    with log.open("ab") as stream:
        for i in range(36):
            stream.write(message(f"later-{i}"))
    receipt = await fleet.call("read", pane_id="p", watch_id=watch["watch_id"], include_tool_results=True)
    assert receipt["next_offset"] == sealed and receipt["items"][0]["text"] == "task"
    assert "previous" not in str(receipt) and "later" not in str(receipt)
    assert tool in receipt["items"]
    consumed = sealed
    seen = []
    while consumed < log.stat().st_size:
        chunk = await fleet.call("read", **args, offset=consumed)
        assert chunk["next_offset"] > consumed
        consumed = chunk["next_offset"]
        seen.extend(r["text"] for r in chunk["items"])
    assert seen == [f"later-{i}" for i in range(36)]


@pytest.mark.asyncio
async def test_agent_latest_is_completion_even_when_call_is_old(fleet: Fleet, tmp_path: Path) -> None:
    await fleet.register()
    log = tmp_path / "late.jsonl"
    fleet.client.snapshot.return_value["panes"][0]["agent_session"] = {"kind": "path", "value": str(log)}
    fleet.client.task_inputs = LocalHerdrClient(fleet.client.machine).task_inputs
    with log.open("wb") as out:
        out.write(b'{"type":"response_item","payload":{"type":"function_call","call_id":"x","name":"read"}}\n')
        for i in range(30):
            out.write(json.dumps({"type": "response_item", "payload": {
                "type": "message", "role": "assistant", "id": f"a{i}", "content": [{"type": "output_text", "text": "work"}],
            }}).encode() + b"\n")
        out.write(b'{"type":"response_item","payload":{"type":"function_call_output","call_id":"x","output":"done"}}\n')
    last = await fleet.call("read", pane_id="p", limit=1, include_tool_results=True)
    tool, = last["items"]
    assert tool["done"] and tool["result"] == "done" and last["truncated"]
    preview = (await fleet.call("list", preview=True))["panes"][0]
    assert preview["latest"]["role"] == "tool" and preview["latest"]["done"]


@pytest.mark.asyncio
async def test_agy_watch_freezes_only_after_visible_work_ends(fleet: Fleet, tmp_path: Path) -> None:
    await fleet.register()
    log = tmp_path / "transcript.jsonl"

    def row(step: int, text: str) -> str:
        return json.dumps({"type": "PLANNER_RESPONSE", "step_index": step, "content": text}) + "\n"

    log.write_text(row(1, "before"), encoding="utf-8")
    fleet.client.snapshot.return_value["panes"][0].update(
        agent="agy", agent_session={"agent": "agy", "kind": "path", "value": str(log)},
    )
    fleet.client.foreground_profile = AsyncMock(return_value={})
    fleet.agent.update(agent_status="working")
    receipt = await fleet.call("follow", pane_id="p", settle_seconds=0)
    wid = receipt["watch_id"]
    fleet.agent.update(agent_status="done", state_change_seq=4)
    box = "\n──────────\n>\n──────────"
    fleet.client.call.return_value = {"read": {"text": "⣾ 1/7 steps · Example 1m 1s" + box}}
    await fleet.svc.refresh_machine("local")
    assert (await fleet.call("read", pane_id="p", watch_id=wid, fail=True))["code"] == "watch_not_settled"
    with log.open("a", encoding="utf-8") as stream:
        stream.write(row(2, "current"))
    fleet.client.call.return_value = {"read": {"text": "Finished" + box}}
    await fleet.svc.refresh_machine("local")
    result = await asyncio.wait_for(fleet.jobs[0].settled(), 1)
    assert result and result.detail == "agy · done"
    with log.open("a", encoding="utf-8") as stream:
        stream.write(row(3, "later"))
    result = await fleet.call("read", pane_id="p", watch_id=wid)
    assert result["items"] == [{"role": "assistant", "text": "current"}]

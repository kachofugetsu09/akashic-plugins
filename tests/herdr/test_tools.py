from __future__ import annotations

import json
from contextlib import nullcontext
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from plugins.herdr.protocol import HerdrError, MachineConfig
from plugins.herdr.remote_bridge import RemoteHerdrClient
from plugins.herdr.service import HerdrService
from plugins.herdr.tools import register_tools
from plugins.jobs.contract import JOB_NOTICES, JobWatch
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

    async def call(self, name: str, *, fail: bool = False, source: bool = True, **kwargs: Any) -> dict[str, Any]:
        async with self.entries["herdr_" + name]["open"]({}) as tool:
            prepared = await tool.prepare(kwargs, Mock(messages=[Mock(session_id="session")]) if source else None)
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
async def test_send(fleet: Fleet, monkeypatch: pytest.MonkeyPatch) -> None:
    await fleet.register()
    for name in ("send", "answer", "read"):
        args: dict[str, Any] = {} if name == "read" else {"text": "hi"}
        err = await fleet.call(name, fail=True, pane_id="gone", **args)
        assert "local/p" in err["suggestions"][0]
    fleet.agent["agent_status"] = "blocked"
    err = await fleet.call("send", fail=True, pane_id="p", text="hi")
    assert err["approval"]["fingerprint"] and not fleet.jobs
    fleet.agent["agent_status"] = "idle"
    send = AsyncMock()
    monkeypatch.setattr(fleet.svc, "send_prompt", send)
    receipt = await fleet.call("send", pane_id="p", text="first")
    assert receipt["baseline_seq"] == 3 and receipt["job_id"] == fleet.jobs[0].job_id

    async def broken(*args: Any) -> None:
        assert len(fleet.jobs) == 2
        raise HerdrError("send", "failed")

    send.side_effect = broken
    await fleet.call("send", fail=True, pane_id="p", text="second")
    assert await fleet.jobs[0].settled() is None and await fleet.jobs[1].settled() is None
    send.side_effect = None
    fleet.ctx.borrow.side_effect = lambda key: nullcontext(None)
    receipt = await fleet.call("send", pane_id="p", text="third")
    assert not receipt["watching"] and receipt["notice"] == "jobs plugin unavailable"
    assert not (await fleet.call("send", pane_id="p", text="fourth", source=False))["watching"]


@pytest.mark.asyncio
async def test_read(fleet: Fleet, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    await fleet.register()
    await fleet.call("send", pane_id="p", text="go", done_file=str(tmp_path / "absent"))
    fleet.agent["state_change_seq"] = 5
    chat = AsyncMock(
        return_value={
            "items": [{"kind": "user", "text": "old"}, {"kind": "assistant", "text": "latest"}],
            "offset": 17,
            "has_older": True,
        }
    )
    monkeypatch.setattr(fleet.svc, "get_chat", chat)
    data = await fleet.call("read", pane_id="p", limit=1)
    assert data["items"] == [{"role": "assistant", "text": "latest"}] and data["next_offset"] == 17
    assert data["waiting_for_done_file"] and data["watching"] and chat.await_args_list[-1].kwargs["mode"] == "tail"
    await fleet.call("read", pane_id="p", offset=17)
    assert chat.await_args_list[-1].kwargs["mode"] == "since" and chat.await_args_list[-1].kwargs["from_offset"] == 17
    fleet.agent["agent_status"] = "blocked"
    monkeypatch.setattr(fleet.svc, "read_screen", AsyncMock(return_value={"text": "a" * 900 + "\033[31mend\033[0m  "}))
    data = await fleet.call("read", pane_id="p", mode="screen", max_chars=500)
    assert data["text"] == "a" * 497 + "end" and data["truncated"] and data["approval"]["fingerprint"]
    long_msg = "SUMMARY_HEAD " + ("x" * 1000) + " TAIL_END"
    chat.return_value = {"items": [{"kind": "assistant", "text": long_msg}], "offset": 20, "has_older": False}
    clipped = await fleet.call("read", pane_id="p", max_chars=500)
    assert clipped["truncated"] and clipped["items"][0]["text"].startswith("SUMMARY_HEAD")
    assert clipped["items"][0]["text"].endswith("TAIL_END") and "已截断" in clipped["items"][0]["text"]


@pytest.mark.asyncio
async def test_answer(fleet: Fleet, monkeypatch: pytest.MonkeyPatch) -> None:
    await fleet.register()
    kwargs: dict[str, Any]
    for kwargs in ({}, {"keys": []}, {"keys": ["enter"], "option": 1}, {"cancel": True, "text": "a"}):
        await fleet.call("answer", fail=True, pane_id="p", **kwargs)
    fleet.agent["agent_status"] = "blocked"
    answer = AsyncMock()
    monkeypatch.setattr(fleet.svc, "answer_blocked", answer)
    fields: dict[str, Any]
    for fields in ({"option": 1}, {"text": "custom"}, {"cancel": True}):
        receipt = await fleet.call("answer", pane_id="p", expected_fingerprint="abc", **fields)
        assert receipt["watching"] == ("cancel" not in fields)
        assert receipt["status"] == "blocked" and receipt["approval"]["fingerprint"]
        assert answer.await_args_list[-1].kwargs["expected_fingerprint"] == "abc"
        assert fields.items() <= answer.await_args_list[-1].kwargs.items()
    assert not (await fleet.call("answer", pane_id="p", keys=["ctrl+c"]))["watching"]
    assert any(c.args[0] == "pane.send_keys" for c in fleet.client.call.await_args_list)
    assert (await fleet.call("answer", pane_id="p", keys=["enter"], notify=True))["watching"]


@pytest.mark.asyncio
async def test_remote_file(fleet: Fleet, monkeypatch: pytest.MonkeyPatch) -> None:
    await fleet.register()
    remote = RemoteHerdrClient(MachineConfig("ssh", "ssh", "ssh", "test"))
    request = AsyncMock(side_effect=[{"mtime_ms": 9}, {"mtime_ms": 9}, {"mtime_ms": 12}])
    monkeypatch.setattr(remote, "_request", request)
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
async def test_stale_fingerprint_cancels_watch_without_sending_keys(fleet: Fleet) -> None:
    await fleet.register()
    fleet.agent["agent_status"] = "blocked"
    error = await fleet.call("answer", fail=True, pane_id="p", option=1, expected_fingerprint="expired")
    assert "变化" in error["error"]
    assert await fleet.jobs[-1].settled() is None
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

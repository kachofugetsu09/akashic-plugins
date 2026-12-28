"""用宿主身份校验、Gateway 路由与真实消息库验证控制请求的作用域和准入。"""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from agent.plugin_composition import CompositionRoot, PluginRuntime
from agent.plugin_composition.host import HOST_INFO
from agent.plugin_composition.plugin_updates import PLUGIN_UPDATES
from agent.plugin_composition.tasks import RESTART_GATE, PluginTasks, RestartGate
from agent.plugins.host import provide_host_services
from agent.restart import RestartPendingError
from plugins.delivery.api import FINAL_OUTPUT_DELIVERY, FinalOutputDelivery
from plugins.gateway.contract import CONTROL_FRAMES
from plugins.gateway.factory import build_control_service
from plugins.gateway.frames import FrameBook
from plugins.gateway.protocol.errors import METHOD_NOT_FOUND, SERVER_OVERLOADED
from plugins.gateway.protocol.router import ConnectionRouter
from plugins.ledger.contract import (
    CHANNEL_ATTACHMENT_READ, MESSAGE_CATALOG, OWNER_STATE, CallRef, Control, Input, Output, ToolCall, ToolResult,
)
from plugins.ledger.log import MessageLog
from plugins.ledger.services import OwnerState
from plugins.operations import plugin as operations
from plugins.operations.contract import OPERATIONS_V1
from plugins.runtime_inspection import plugin as inspection
from plugins.turn_projection import plugin as projection
from plugins.ui.contract import WEB_UI


@pytest.fixture
async def runtime(tmp_path):
    root = CompositionRoot("test-root")
    gate = RestartGate(boot_id="test", supervised=False)
    tasks = PluginTasks()
    log = MessageLog(tmp_path / "sessions.db")
    frames = FrameBook()
    installer = Mock(wait_idle=AsyncMock())
    delivery = FinalOutputDelivery()

    async def mount(plugin):
        name = plugin.name
        return await root.mount(plugin.apply, name=name, inject=getattr(plugin, "inject", ()),
                                runtime=PluginRuntime(name, "1", tmp_path, tmp_path, tmp_path, {}))

    async def listen(ctx):
        service = build_control_service(ctx, workspace_token=None)
        await ctx.effect(lambda: service.shutdown, label="control-service")
        replies = asyncio.Queue()
        router = ConnectionRouter(service, replies.put)

        async def request(method, **params):
            await router.handle_line(json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode())
            return replies.get_nowait()

        assert "result" in await request("initialize", protocolVersion="2.0", clientInfo={"name": "test", "version": "1"})
        await router.handle_line(b'{"jsonrpc":"2.0","method":"initialized"}')
        state.request = request

    state = SimpleNamespace(root=root, gate=gate, log=log, delivery=delivery, installer=installer, mount=mount)
    try:
        await provide_host_services(root, (), boot_id=gate.boot_id, resolve_command=Mock(),
                                    runtime_generations=lambda: ({}, {}), runtime_updating=lambda: False,
                                    live_root=lambda: root, installer=installer, tasks=tasks,
                                    restart_gate=gate, host_ready=None)
        await root.context.provide(MESSAGE_CATALOG, log.catalog())
        await root.context.provide(OWNER_STATE, OwnerState(log))
        await root.context.provide(CHANNEL_ATTACHMENT_READ, Mock())
        await root.context.provide(CONTROL_FRAMES, frames)
        await root.context.provide(FINAL_OUTPUT_DELIVERY, delivery)
        await root.mount(listen, name="listener", runtime=PluginRuntime("gateway", "1", tmp_path, tmp_path, tmp_path, {}),
                         inject=(HOST_INFO, MESSAGE_CATALOG, OWNER_STATE, CHANNEL_ATTACHMENT_READ,
                                 CONTROL_FRAMES, RESTART_GATE, PLUGIN_UPDATES))
        yield state
    finally:
        await root.dispose()
        await tasks.close()
        frames.close()
        log.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("mirror", [False, True])
async def test_capabilities_drain(runtime, mirror):
    await runtime.mount(operations)
    owner = await runtime.mount(inspection)
    method = "inspection/capabilities.get"

    async def invoke():
        with runtime.root.context.borrow(OPERATIONS_V1) as bus:
            return await bus.invoke(["inspection", "capabilities"], actor="agent")

    direct = (await runtime.request(method))["result"]
    assert {"name": method, "owner": inspection.name} in direct["rpc_methods"]
    result = await invoke()
    assert result.ok and result.data == direct

    entered, release, closed = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def bootstrap():
        entered.set()
        await release.wait()
        return b'{"modules":[]}'

    await runtime.root.context.provide(WEB_UI, SimpleNamespace(bootstrap=bootstrap))
    owner.context.on_admission_closed(closed.set)
    async with asyncio.timeout(5), asyncio.TaskGroup() as group:
        request = group.create_task(invoke() if mirror else runtime.request(method))
        await entered.wait()
        drain = group.create_task(owner.dispose())
        await closed.wait()
        assert not drain.done()
        assert (await runtime.request(method))["error"]["code"] == METHOD_NOT_FOUND
        release.set()
    assert request.result().ok if mirror else "result" in request.result()
    assert (await invoke()).error_code == "unknown_operation"


JOB = "job:deploy"
PARAMS = dict(request_id="deploy", boot_id="test", session_id="s", call_message_id="call", call_part_index=0)


@pytest.fixture
async def deployment(runtime, monkeypatch):
    await runtime.mount(projection)
    # 等待指定快照真正被投影，避免用调度延时猜测 waiter 已经处理了哪条消息。
    runtime.projected = asyncio.Event()
    provider = runtime.root.context.require(projection.TURN_PROJECTION)
    project = provider.project

    def observe(messages, source, **kwargs):
        turns = project(messages, source, **kwargs)
        runtime.projected.set()
        return turns

    monkeypatch.setattr(provider, "project", observe)
    log = runtime.log
    log.save_binding("shell", {"target": "shell"})
    ref = CallRef("call", 0)

    def append(key, body, source=JOB):
        author = {Input: "user", Output: "assistant", ToolResult: "tool", Control: "app"}[type(body)]
        writer = log.writer("s", source=source, author=author, body_types=(type(body),), content={},
                            check_call=lambda call: None, call_ref=ref if isinstance(body, ToolResult) else None)
        return writer.append(key, body)

    append("input", Input(()), "conversation")
    runtime.early = append("early", Output((), "continue"))
    append("call", Output((ToolCall("shell", {}),), "continue"))
    runtime.delivered = asyncio.Event()
    runtime.waiting = asyncio.Event()

    async def wait(reader, turn):
        assert turn.source == JOB and turn.ending_message_id == "final"
        runtime.waiting.set()
        await runtime.delivered.wait()

    runtime.delivery.register("job:", SimpleNamespace(wait=wait))
    assert (await runtime.request("runtime/prepare-stop", **PARAMS, arm_only=True))["result"]["state"] == "armed"
    runtime.result = append("result", ToolResult(ref, "success", ()))
    runtime.append = append
    return runtime


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["failure", "pause"])
@pytest.mark.parametrize("before", [True, False])
async def test_interrupted_job_reopens_admission(deployment, action, before):
    d = deployment
    control = Control(action, d.result.seq, "private upstream detail")
    if before:
        d.append("stopped", control)
        d.append("partial", Control("resume", d.early.seq))
        d.append("other-resume", Control("resume", d.result.seq), "conversation")
    async with asyncio.timeout(5), asyncio.TaskGroup() as group:
        stop = group.create_task(d.request("runtime/prepare-stop", **PARAMS))
        if not before:
            await d.projected.wait()
            with pytest.raises(RestartPendingError):
                d.gate.acquire()
            d.projected.clear()
            d.append("chat", Output((), "complete"), "conversation")
            await d.projected.wait()
            assert not stop.done() and not d.waiting.is_set()
            d.append("stopped", control)
    assert stop.result()["error"]["code"] == SERVER_OVERLOADED
    error = stop.result()["error"]["message"]
    assert ("失败" if action == "failure" else "暂停") in error and control.reason not in error
    d.gate.acquire().release()
    assert not d.waiting.is_set()
    d.installer.wait_idle.assert_not_awaited()
    reader = d.log.reader("s")
    assert projection.TurnProjection().project(reader.snapshot(), JOB)[-1].status == "open"
    d.append("retry", Control("resume", reader.head()))
    d.append("retried", Output((), "complete"))
    assert projection.TurnProjection().project(reader.snapshot(), JOB)[-1].status == "complete"
    assert d.gate.accepting


@pytest.mark.asyncio
@pytest.mark.parametrize("recovery", ["resume", "input"])
async def test_only_recovered_job_delivery_and_drain_allow_stop(deployment, recovery, monkeypatch):
    d = deployment
    failed = d.append("failure", Control("failure", d.result.seq))
    d.append("recovery", Control("resume", failed.seq) if recovery == "resume" else Input(()))
    d.append("stale", Control("pause", d.early.seq))
    d.append("other-failure", Control("failure", d.result.seq), "job:other")
    d.append("other-final", Output((), "complete"), "conversation")
    permit = d.gate.acquire()
    draining, idle, updating = asyncio.Event(), asyncio.Event(), asyncio.Event()
    wait_drained = d.gate.wait_drained

    async def observe_drain(timeout_s):
        draining.set()
        await wait_drained(timeout_s)

    async def wait_idle():
        updating.set()
        await idle.wait()

    monkeypatch.setattr(d.gate, "wait_drained", observe_drain)
    d.installer.wait_idle.side_effect = wait_idle
    async with asyncio.timeout(5), asyncio.TaskGroup() as group:
        stop = group.create_task(d.request("runtime/prepare-stop", **PARAMS))
        await d.projected.wait()
        assert not stop.done() and not d.waiting.is_set()
        d.append("final", Output((), "complete"))
        await d.waiting.wait()
        assert not draining.is_set()
        d.delivered.set()
        await draining.wait()
        d.installer.wait_idle.assert_not_awaited()
        permit.release()
        await updating.wait()
        assert not stop.done()
        idle.set()
    d.installer.wait_idle.assert_awaited_once()
    assert stop.result()["result"] == {"state": "drained", "bootId": "test", "rootIdentity": "test-root",
                                       "endingMessageId": "final"}

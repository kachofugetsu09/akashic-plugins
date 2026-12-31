"""临时 Git 发行分支、实际 Shell 子进程、会话账本与有回执的本地发送者。"""
from __future__ import annotations

import asyncio
import json
import os
import shlex
import shutil
import subprocess
import sys
import threading
from collections.abc import Mapping
from contextlib import asynccontextmanager, nullcontext
from pathlib import Path

import pytest

from agent.plugin_composition import ServiceKey
from agent.plugin_composition.config_input import save_config
from agent.plugin_composition.plugin_updates import PluginUpdates
from agent.plugins import manager
from agent.plugins.install import install_git_plugin
from agent.plugins.manifest import workspace_plugin_data_dir
from bootstrap.init_workspace import init_workspace
from bootstrap.local_management import mount
from bootstrap.workspace_lock import WorkspaceMaintenanceLock
from plugins.content.contract import CONTENT
from plugins.context.contract import MATERIALS_V4
from plugins.conversation.contract import CHECK_ORIGIN
from plugins.delivery.contract import DELIVERY_GUARDED_START
from plugins.ledger.contract import (
    BINDINGS, MESSAGE_CATALOG, MESSAGE_WRITERS, OWNER_STATE, CallRef, ContentPart, Input, Output, ToolCall,
)
from plugins.tools.api import MessageReply
from plugins.tools.contract import ALL_TOOLS, TOOLS
from tests.test_plugin_install import _commit

CORE = Path(manager.__file__).resolve().parents[2]
PLUGINS = Path(__file__).resolve().parents[2] / "plugins"
TARGET = "skills@release"
PROBE = '''
import asyncio
import json
from contextlib import asynccontextmanager
from agent.plugin_composition import ServiceKey
from plugins.ledger.contract import BINDINGS, MESSAGE_CATALOG, MESSAGE_WRITERS
from plugins.tools.contract import TOOLS, ALL_TOOLS
from plugins.content.contract import CONTENT
from plugins.conversation.contract import CHECK_ORIGIN
from plugins.delivery.contract import DELIVERY_SENDERS
from plugins.delivery.api import Receipt

api_version = 3
name = "probe"
version = "1.0.0"
inject = (BINDINGS, MESSAGE_CATALOG, MESSAGE_WRITERS, CONTENT, TOOLS, ALL_TOOLS, CHECK_ORIGIN, DELIVERY_SENDERS)
sent = asyncio.Queue()
waiting = asyncio.Event()


async def apply(ctx):
    class Sender:
        idempotent = True

        async def send(self, key, address, message):
            row = (message.message_id, address, message.session_id)
            with (ctx.runtime.workspace / "sent.jsonl").open("a") as stream:
                stream.write(json.dumps(row) + "\\n")
            sent.put_nowait(row)
            if message.message_id.endswith(":result-waiting"):
                waiting.set()
                await barrier.wait()
            return Receipt(status="delivered", provider_ids=(key,))

        async def query(self, key, address):
            return None

    @asynccontextmanager
    async def sender():
        yield Sender()

    barrier = asyncio.Event()
    await ctx.provide(ServiceKey("probe.barrier"), barrier)
    await ctx.require(DELIVERY_SENDERS).register(ctx, name="local", idempotent=True, open=sender)
'''


def prepare(tmp_path, monkeypatch, case):
    ws, repo, home = tmp_path / "ws", tmp_path / "repo", tmp_path / "home"
    for key in tuple(os.environ):
        if key.startswith("AKASHIC_") and key != "AKASHIC_AGENT_ROOT":
            monkeypatch.delenv(key)
    for key, value in {"AKASHIC_PLUGIN_HOME": home, "AKASHIC_EXTRA_REPO": repo, "AKASHIC_WORKSPACE": ws,
                       "AKASHIC_CONFIG": ws / "config.toml", "HOME": tmp_path}.items():
        monkeypatch.setenv(key, str(value))
    init_workspace(workspace=ws, config_path=ws / "config.toml")
    save_config(workspace_plugin_data_dir(ws, "context", "builtin"), {"prompt_sources": {"skills": TARGET}})
    built = tmp_path / "built"
    ignore = shutil.ignore_patterns("__pycache__", ".git", "node_modules")
    for name in ("assets", "content", "ledger", "delivery", "delivery_policy", "tools", "context", "shell",
                 "host_execution", "plugin_update", "commands", "sources", "conversation", "turn_projection"):
        shutil.copytree(PLUGINS / name, built / name, ignore=ignore)
    (built / "probe").mkdir()
    (built / "probe" / "plugin.py").write_text(PROBE)
    shutil.copytree(PLUGINS / "skills", repo, ignore=ignore)
    _commit(repo)
    install_git_plugin(workspace=ws, source=str(repo), marketplace="release", plugins_home=home)
    src = repo / "plugin.py"
    newer = src.read_text().replace('version = "1.0.0"', 'version = "2.0.0"')
    if case in ("failure", "timeout"):
        gate = """
        from agent.plugin_composition import ServiceKey
        with ctx.borrow(ServiceKey("probe.barrier")) as barrier:
            await barrier.wait()
""" if case == "timeout" else ""
        newer += f"""
    if (ctx.runtime.workspace / "reject").exists():
{gate}
        raise ValueError("private runtime detail")
"""
        (ws / "reject").touch()
    src.write_text(newer)
    _commit(repo)
    subprocess.run(["git", "branch", "release/skills"], cwd=repo, check=True)


@asynccontextmanager
async def runtime(tmp_path):
    ws = tmp_path / "ws"
    lock = WorkspaceMaintenanceLock(ws)
    lock.acquire()
    try:
        host = manager.PluginManager([tmp_path / "built"], workspace=ws, installed_cache_root=tmp_path / "home/cache")
        try:
            await host.load_all()
            assert host.live_root is not None
            await mount(host.live_root, ws)
            yield host
        finally:
            await host.terminate_all()
    finally:
        lock.release()


async def invoke(host, tmp_path, case, *, turn=""):
    ctx = host.generation("probe").fiber.context
    ws = tmp_path / "ws"
    name = "plugin_install" if case == "tool" else "shell"
    async with ctx.runtime_scope():
        bindings = ctx.require(BINDINGS)
        ref = next(item for item in ctx.require(ALL_TOOLS)().refs if item.name == name)
        binding = await ctx.require(TOOLS).bind(ref, bindings)
        writer = ctx.require(MESSAGE_WRITERS).bind(
            ctx, author="probe", source="lab", body_types=(Input, Output),
            content={"text": ctx.require(CONTENT).check_text, "channel.origin": ctx.require(CHECK_ORIGIN)},
            check_call=lambda call: bindings.describe(call.binding_id, TOOLS),
        )("session-a")
        reader = ctx.require(MESSAGE_CATALOG).reader("session-a")

        def prompt(address):
            origin = ContentPart("channel.origin", {"channel": "local", "chat_id": address, "sender": "tester"})
            return Input((origin, ContentPart("text", "upgrade")))

        try:
            await writer.append_async("first" + turn, prompt("original"))
            if case == "tool":
                arguments = {"source": str(tmp_path / "repo"), "marketplace": "release", "ref": "release/skills"}
            else:
                cmd = shlex.join([sys.executable, "-B", str(CORE / "main.py"), "pkg", "upgrade", "skills",
                                  "--timeout", "0.05" if case == "timeout" else "50", "--json",
                                  "--workspace", str(ws), "--config", str(ws / "config.toml")])
                if case == "tamper":
                    cmd = 'export AKASHIC_CALL_CONTEXT="{}"; ' + cmd
                arguments = {"command": cmd, "description": "integration", "login": False, "yield_time_ms": 20000}
            call = ToolCall(binding, arguments)
            await writer.append_async("call" + turn, Output((ContentPart("text", "action"), call), "continue"))
            await writer.append_async("newer" + turn, prompt("other"))
            reply = MessageReply("result" + turn, CallRef("call" + turn, 1), reader, writer, lambda _: None)
            source = reply.source()
            async with bindings.open(binding, TOOLS) as (tools, metadata), tools.open(metadata) as tool:
                prepared = await tool.prepare(reply.request().arguments, source)
                assert not isinstance(prepared, str), prepared
                response = await tool.invoke(source.effect_key, prepared)
                assert response.outcome == "success", response
                value = json.loads(response.parts[0].value)
                if case == "tool":
                    assert value["state"] in ("accepted", "active")
                    return value["update_id"]
                result, = json.loads(value["output"])
                if case == "disabled":
                    assert value["exit_code"] == 0 and result["result"] == "upgraded"
                    assert result["landed"] and result["notification"] == "bound"
                    assert "已安装但未启用" in result["detail"] and result["disabled_reason"]
                    return result["update_id"]
                assert value["exit_code"] == 0 and result["result"] == "in-progress"
                assert result["notification"] == ("unbound" if case == "tamper" else "bound")
                if case != "timeout":
                    blocker = result["handoff"]["blockers"][0]
                    assert blocker["plugin_id"] == TARGET and blocker["origin"] == "context"
                return result["update_id"]
        finally:
            writer.expire()


async def receive(host, identity, event):
    sent = host.generation("probe").instance.module.sent
    mid = identity + ":result-" + event
    assert await asyncio.wait_for(sent.get(), 5) == (mid, "original", "session-a")
    ctx = host.generation("plugin_update").fiber.context
    async with ctx.runtime_scope():
        reader = ctx.require(MESSAGE_CATALOG).reader
        message = reader("session-a").get(mid)
        assert message.author == "plugin_update" and reader("session-b").get(mid) is None
        assert identity in message.body.parts[0].value and "private runtime detail" not in message.body.parts[0].value
        deliveries = ctx.require(DELIVERY_GUARDED_START).open(ctx)
        await asyncio.wait_for(deliveries.wait_idle("local", "original"), 5)
        assert deliveries.receipt(mid, "local").status == "delivered"


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["tool", "failure", "timeout", "restart", "tamper", "waiting"])
async def test_update_receipts(tmp_path, monkeypatch, case):
    if case != "tool" and not hasattr(PluginUpdates, "register_origin"):
        pytest.skip("固定的旧 Core 尚未提供原生调用来源，仍运行 plugin_install 兼容场景")
    prepare(tmp_path, monkeypatch, case)
    ws = tmp_path / "ws"
    expected = []
    async with runtime(tmp_path) as host:
        old = host.generation(TARGET)
        if case == "waiting":
            monkeypatch.setattr(host, "POST_PUBLISH_TIMEOUT_SECONDS", 4.0)
        hold = case in ("failure", "restart", "tamper", "waiting")
        scope = host.live_root.context.require(MATERIALS_V4).bind() if hold else nullcontext()
        async with asyncio.timeout(30), scope:
            identity = await invoke(host, tmp_path, case)
            if hold:
                assert not old.scope.closed and host.read_update(identity).state == "accepted"
            ctx = host.generation("plugin_update").fiber.context
            async with ctx.runtime_scope():
                state = ctx.require(OWNER_STATE)
                store = state.open(ctx) if case == "tool" else state.open_scoped(ctx, "native-updates")
                record = store.read(identity)
                if case == "tamper":
                    assert record is None
                else:
                    assert record.value["session_id"] == "session-a"
                    sink = record.value["sink"]
                    assert isinstance(sink, Mapping) and sink["address"] == "original"
            if case == "waiting":
                # 提醒投递仍在进行时由宿主切到 active，不能漏掉第二份回执。
                await asyncio.wait_for(host.generation("probe").instance.module.waiting.wait(), 6)
                assert host.read_update(identity).state == "accepted"
            if case == "restart":
                stop = asyncio.create_task(host.terminate_all())
                await asyncio.sleep(0)
                assert not stop.done()
        if case == "restart":
            await asyncio.wait_for(stop, 8)
        elif case == "waiting":
            await asyncio.wait_for(host.wait_idle(), 6)
            assert host.read_update(identity).state == "active"
            host.live_root.context.require(ServiceKey("probe.barrier")).set()
            await receive(host, identity, "waiting")
            expected.append("waiting")
        elif case in ("failure", "timeout"):
            if case == "timeout":
                assert host.read_update(identity).state == "accepted"
                host.live_root.context.require(ServiceKey("probe.barrier")).set()
            await receive(host, identity, "failed")
            expected.append("failed")
            assert host.read_update(identity).state == "failed"
            (ws / "reject").unlink()
            await host.retry_runtime_recovery(TARGET)
        if case not in ("tamper", "restart"):
            await receive(host, identity, "active")
            expected.append("active")
        if case != "restart":
            await asyncio.wait_for(host.wait_idle(), 6)
            assert host.read_update(identity).state == "active"

    async with runtime(tmp_path) as boot:
        if case == "restart":
            await receive(boot, identity, "active")
            expected.append("active")
        assert boot.generation(TARGET).instance.version == "2.0.0"
        assert boot.read_update(identity).state == "active"
        for _ in range(3):
            await boot.reconcile_changed(plugin_ids=frozenset({TARGET}))
    sent = ws / "sent.jsonl"
    rows = [json.loads(line) for line in sent.read_text().splitlines()] if sent.exists() else []
    assert rows == [[identity + ":result-" + event, "original", "session-a"] for event in expected]


@pytest.mark.asyncio
@pytest.mark.skipif(not hasattr(PluginUpdates, "change_batches"), reason="需要原 ID 的取代记录")
async def test_later_install_changes_selection_without_publishing_a_second_terminal_result(tmp_path, monkeypatch):
    prepare(tmp_path, monkeypatch, "tool")
    repo = tmp_path / "repo"
    ids = []
    for phase in ("first", "reopen"):
        async with runtime(tmp_path) as host:
            if phase == "first":
                ids.append(await invoke(host, tmp_path, "tool"))
                await receive(host, ids[-1], "active")
            else:
                assert host.read_update(ids[0]).state == "superseded"
            path = repo / "plugin.py"
            path.write_text(path.read_text() + f"\nREVISION = {phase!r}\n")
            _commit(repo)
            subprocess.run(["git", "branch", "-f", "release/skills"], cwd=repo, check=True)
            ids.append(await invoke(host, tmp_path, "tool", turn=phase))
            await receive(host, ids[-1], "active")
            assert len(set(ids)) == len(ids)
            assert host.read_update(ids[-2]).state == "superseded"
    rows = (tmp_path / "ws/sent.jsonl").read_text().splitlines()
    assert [json.loads(row) for row in rows] == [[key + ":result-active", "original", "session-a"] for key in ids]


@pytest.mark.asyncio
@pytest.mark.skipif(not hasattr(PluginUpdates, "change_batches"), reason="需要宿主包决定和增量通知")
async def test_disabled_package_reports_only_the_host_decision_and_replays_no_success(tmp_path, monkeypatch):
    prepare(tmp_path, monkeypatch, "disabled")
    repo = tmp_path / "repo"
    subprocess.run(["git", "switch", "--orphan", "index"], cwd=repo, check=True)
    (repo / "index.json").write_text(json.dumps({
        "schema_version": 1,
        "groups": {"lab": {"title": "Lab", "description": "", "required": False, "members": ["skills"]}},
        "packages": {"skills": {"group": "lab", "desc": "", "requires": [],
                                "needs": ["command:private-absent-command"], "images": [], "size_bytes": 1}},
    }))
    _commit(repo)
    subprocess.run(["git", "switch", "release/skills"], cwd=repo, check=True)
    async with runtime(tmp_path) as host:
        identity = await invoke(host, tmp_path, "disabled")
        await host.wait_idle()
        await receive(host, identity, "superseded")
        status = host.read_update(identity)
        assert status.state == "superseded" and status.landed and status.disabled_reason
        assert host.generation(TARGET) is None
        ctx = host.generation("plugin_update").fiber.context
        async with ctx.runtime_scope():
            reader = ctx.require(MESSAGE_CATALOG).reader("session-a")
            text = reader.get(identity + ":result-superseded").body.parts[0].value
            assert isinstance(text, str)
            assert "已安装但未启用" in text and "前置条件" in text
            assert "private-absent-command" not in text and "已激活" not in text
            assert reader.get(identity + ":result-active") is None
    async with runtime(tmp_path) as boot:
        assert boot.read_update(identity).disabled_reason == status.disabled_reason
        assert boot.generation(TARGET) is None
        await boot.reconcile_changed()
    rows = (tmp_path / "ws/sent.jsonl").read_text().splitlines()
    assert [json.loads(row) for row in rows] == [[identity + ":result-superseded", "original", "session-a"]]


@pytest.mark.asyncio
@pytest.mark.skipif(not hasattr(PluginUpdates, "change_batches"), reason="需要增量回执接口")
async def test_transient_origin_read_failure_does_not_kill_subscription(tmp_path, monkeypatch):
    prepare(tmp_path, monkeypatch, "failure")
    async with runtime(tmp_path) as host:
        ctx = host.generation("plugin_update").fiber.context
        async with ctx.runtime_scope():
            store = type(ctx.require(OWNER_STATE).open_scoped(ctx, "native-updates"))
        transient = asyncio.Event()
        read = store.read_committed_async

        async def interrupted(owner, key):
            if key == identity and not transient.is_set() and host.read_update(key).state == "failed":
                transient.set()
                raise OSError("transient origin read failure")
            return await read(owner, key)

        async with host.live_root.context.require(MATERIALS_V4).bind():
            identity = await invoke(host, tmp_path, "failure")
            monkeypatch.setattr(store, "read_committed_async", interrupted)
        await asyncio.wait_for(transient.wait(), 8)
        await host.reconcile_changed(plugin_ids=frozenset())
        await receive(host, identity, "failed")
        (tmp_path / "ws/reject").unlink()
        await host.retry_runtime_recovery(TARGET)
        await receive(host, identity, "active")
        assert len((tmp_path / "ws/sent.jsonl").read_text().splitlines()) == 2


@pytest.mark.asyncio
@pytest.mark.skipif(not hasattr(PluginUpdates, "change_batches"), reason="需要增量回执接口")
async def test_boot_pages_orphan_origins_once_then_real_failure_and_recovery(tmp_path, monkeypatch):
    prepare(tmp_path, monkeypatch, "failure")
    async with runtime(tmp_path) as prior:
        ctx = prior.generation("plugin_update").fiber.context
        async with ctx.runtime_scope():
            origins = ctx.require(OWNER_STATE).open_scoped(ctx, "native-updates")

            def seed(tx):
                for i in range(1000):
                    tx.save(f"orphan{i:04d}", {"session_id": "session-a", "sink": None}, expected_version=None)

            await origins.transact_async(seed)

    loop = asyncio.get_running_loop()
    loaded = asyncio.Event()
    pages = []
    read = manager.ReloadJournal.updates

    def observed(journal, identities):
        result = read(journal, identities)
        if any(key.startswith("orphan") for key in identities):
            pages.append((identities, threading.get_ident()))
            if "orphan0000" in identities:
                loop.call_soon_threadsafe(loaded.set)
        return result

    monkeypatch.setattr(manager.ReloadJournal, "updates", observed)
    async with runtime(tmp_path) as host:
        await asyncio.wait_for(loaded.wait(), 8)
        async with host.live_root.context.require(MATERIALS_V4).bind():
            identity = await invoke(host, tmp_path, "failure")
        await receive(host, identity, "failed")
        for _ in range(3):
            await host.reconcile_changed(plugin_ids=frozenset())
        (tmp_path / "ws/reject").unlink()
        await host.retry_runtime_recovery(TARGET)
        await receive(host, identity, "active")
        assert host.read_update(identity).previous_error
        assert all(len(keys) <= 64 and worker != threading.get_ident() for keys, worker in pages)
        assert sorted(key for keys, _ in pages for key in keys) == [f"orphan{i:04d}" for i in range(1000)]

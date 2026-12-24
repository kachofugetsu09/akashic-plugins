"""真实驱动、Fiber 和文件数据库的跨轮资源边界。"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
import sqlite3
from typing import Any

from aiohttp import web
import httpx
import pytest

from agent.plugin_composition import CompositionRoot, Context, FiberState, PluginRuntime
from plugins.models.composition import CompositionLog
from plugins.models.contract import (
    CHAT_MODELS, MODEL_DRIVERS, CapabilitySources, ModelCapabilities, ModelRequest,
)
from plugins.models.settings import MODEL_SETTINGS, AddConnection, AddModel, UpdateConnection
from plugins.models.state import ModelsState
from plugins.models.store import ModelsStore
from plugins.models.usage import CacheUsage, _Checkpoint
from plugins.openai_compatible import driver as openai


def registry(path: Path, endpoint: str) -> ModelsStore:
    store = ModelsStore(path / "models.db", path / "backup")
    store.initialize()
    rev = store.add_connection(AddConnection(
        0, "c", "local", "openai-compatible", endpoint, "a", {"api_key": "one"},
    ))
    store.add_model(AddModel(rev, "m", "c", "chat", "test", ModelCapabilities(), CapabilitySources()))
    return store


@asynccontextmanager
async def runtime(path: Path, *, barrier: asyncio.Barrier | None = None):
    """用回环服务记录传输身份、凭据和 Cookie。"""
    requests: list[tuple[asyncio.Transport | None, str, str | None]] = []

    async def receive(request: web.Request):
        await request.read()
        requests.append((request.transport, request.headers["Authorization"], request.headers.get("Cookie")))
        if barrier is not None:
            await barrier.wait()
        return web.Response(content_type="text/event-stream", headers={"Set-Cookie": "session=old; Path=/"},
                            text='data: {"choices":[{"index":0,"delta":{"content":"ok"},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n')

    async def catalog(request: web.Request):
        return web.json_response({"data": []})

    app = web.Application()
    app.router.add_get("/models", catalog)
    app.router.add_post("/chat/completions", receive)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 0).start()
    store = registry(path, f"http://127.0.0.1:{runner.addresses[0][1]}")
    root = CompositionRoot("pool")
    states: list[ModelsState] = []

    async def models(ctx: Context):
        state = ModelsState(store, context=ctx)
        states.append(state)
        await ctx.effect(lambda: store.close)
        await ctx.provide(MODEL_DRIVERS, state.drivers)
        await ctx.provide(CHAT_MODELS, state.chat_models)
        await ctx.provide(MODEL_SETTINGS, state.settings)

    async def provider(ctx: Context):
        await ctx.require(MODEL_DRIVERS).register(ctx, openai.definition())

    async def mount(name, setup):
        fiber = await root.mount(setup, name=name, inject=(MODEL_DRIVERS,) if setup is provider else (),
                                 runtime=PluginRuntime(name, "test", path, path, path, {}))
        assert fiber.state is FiberState.ACTIVE, fiber.error
        return fiber

    try:
        owner = await mount("models", models)
        driver = await mount("driver", provider)
        yield states[0], requests, driver, owner, lambda: mount("replacement", provider)
    finally:
        await root.dispose()
        await runner.cleanup()


async def turn(state: ModelsState, model_id: str = "m"):
    async with state.execution(model_id, None) as execution:
        result = await execution.chat().complete(ModelRequest([{"role": "user", "content": "hi"}]))
        assert result.content == "ok"


@pytest.fixture
def clients(monkeypatch: pytest.MonkeyPatch):
    created: list[httpx.AsyncClient] = []
    factory = openai._client

    def observe(*args: Any, **kwargs: Any):
        client = factory(*args, **kwargs)
        created.append(client)
        return client

    monkeypatch.setattr(openai, "_client", observe)
    return created


@pytest.mark.asyncio
async def test_http_reuse_refresh_change_and_unload(tmp_path, clients):
    async with runtime(tmp_path) as (state, requests, driver, owner, reload_driver):
        await turn(state)
        handle = state.store.credential_handle("c", "a")
        await handle.refresh({"api_key": "two"})
        await turn(state)
        assert len(clients) == 1 and not clients[0].is_closed
        assert requests[0][0] is requests[1][0]
        assert [item[1:] for item in requests] == [("Bearer one", None), ("Bearer two", None)]

        snapshot = state.store.read_snapshot()
        await state.apply_change(UpdateConnection(
            snapshot.revision, "c", "changed", "b", credential={"api_key": "three"},
        ))
        assert all(client.is_closed for client in clients)
        with pytest.raises(RuntimeError, match="credential is unavailable"):
            await handle.read()
        await turn(state)
        assert requests[-1][1:] == ("Bearer three", None)
        assert requests[-1][0] is not requests[0][0]
        await driver.dispose()
        assert all(client.is_closed for client in clients)
        await reload_driver()
        await turn(state)
        assert requests[-1][0] is not requests[-2][0]
        await owner.dispose()
        assert all(client.is_closed for client in clients)


@pytest.mark.asyncio
async def test_driver_drain_waits_for_checkout(tmp_path, clients):
    async with runtime(tmp_path) as (state, _, driver, *_rest):
        draining = asyncio.Event()
        driver.context.on_admission_closed(draining.set)
        async with state.execution("m", None) as execution:
            bound = execution.chat()
            await bound.complete(ModelRequest([{"role": "user", "content": "hi"}]))
            unload = asyncio.create_task(driver.dispose())
            async with asyncio.timeout(5):
                await draining.wait()
            assert not unload.done() and not clients[0].is_closed
        await unload
        assert clients[0].is_closed
        with pytest.raises(RuntimeError, match="execution 已结束"):
            await bound.complete(ModelRequest([]))


@contextmanager
def track_connections(monkeypatch: pytest.MonkeyPatch):
    connect = sqlite3.connect
    connections: list[sqlite3.Connection] = []

    def observe(*args: Any, **kwargs: Any):
        db = connect(*args, **kwargs)
        connections.append(db)
        return db

    with monkeypatch.context() as patch:
        patch.setattr(sqlite3, "connect", observe)
        yield connections


@pytest.mark.asyncio
async def test_sqlite_reuse_and_external_refresh(tmp_path, monkeypatch):
    store = registry(tmp_path, "http://127.0.0.1")
    handle = store.credential_handle("c", "a")
    checkpoint = _Checkpoint(tmp_path / "usage.db")
    try:
        with track_connections(monkeypatch) as connections:
            for head in range(20):
                assert (await handle.read())["api_key"] == "one"
                await asyncio.to_thread(checkpoint.save, {"s": head}, {}, [], frozenset())
                assert checkpoint.load(frozenset()) == ({"s": head}, {})
                assert store.read_snapshot() is not None
            assert len(connections) == 2
        await store.credential_handle("c", "a").refresh({"api_key": "updated"})
        assert (await handle.read())["api_key"] == "updated"
        store.path.chmod(0o644)
        with pytest.raises(RuntimeError, match="0600"):
            await handle.read()
        store.path.chmod(0o600)
        store.integrity_check()
    finally:
        checkpoint.close()
        store.close()
    for db in connections:
        with pytest.raises(sqlite3.ProgrammingError):
            _ = db.execute("SELECT 1")


def test_checkpoint_rebuild_and_rollback(tmp_path):
    path = tmp_path / "checkpoint.db"
    checkpoint = _Checkpoint(path)
    try:
        checkpoint.save({"s": 1}, {}, [], frozenset())
        with pytest.raises(OverflowError):
            checkpoint.save({"s": 1 << 80}, {}, ["s"], frozenset())
        assert checkpoint.load(frozenset())[0] == {"s": 1}
        path.unlink()
        checkpoint.save({"new": 2}, {}, [], frozenset())
        assert checkpoint.load(frozenset())[0] == {"new": 2}
        assert checkpoint.load(frozenset({"changed"})) == ({}, {})
        assert not path.exists()
    finally:
        checkpoint.close()


@pytest.mark.asyncio
async def test_concurrent_execution_gets_its_own_client(tmp_path, clients):
    async with runtime(tmp_path, barrier=asyncio.Barrier(2)) as (state, requests, driver, *_):
        async with asyncio.timeout(10):
            for _ in range(2):
                await asyncio.gather(turn(state), turn(state))
        first = {transport for transport, _, _ in requests[:2]}
        assert len(first) == 2
        assert {transport for transport, _, _ in requests[2:]} == first
        assert all(cookie is None for _, _, cookie in requests)
        assert len(clients) == 2 and all(not client.is_closed for client in clients)
        await driver.dispose()
        assert all(client.is_closed for client in clients)


@pytest.mark.asyncio
@pytest.mark.parametrize("last", [True, False])
async def test_fifth_checkout_never_displaces_four_regular_clients(tmp_path, clients, last):
    """固定第五条的借出次序，让它分别最后和最先归还。"""
    async with runtime(tmp_path) as (state, requests, _, owner, _reload):
        ready = asyncio.Barrier(5)
        release = asyncio.Event()

        async def hold():
            async with state.execution("m", None) as execution:
                await execution.chat().complete(ModelRequest([{"role": "user", "content": "hold"}]))
                await ready.wait()
                await release.wait()

        async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
            regular = [tasks.create_task(hold()) for _ in range(4)]
            await ready.wait()
            original = {transport for transport, _, _ in requests}
            assert len(original) == 4
            async with state.execution("m", None) as fifth:
                await fifth.chat().complete(ModelRequest([{"role": "user", "content": "extra"}]))
                assert requests[-1][0] not in original
                if last:
                    release.set()
                    await asyncio.gather(*regular)
            assert clients[4].is_closed
            assert all(not client.is_closed for client in clients[:4])
            release.set()

        release.clear()
        async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
            for _ in range(4):
                tasks.create_task(hold())
            await ready.wait()
            assert {transport for transport, _, _ in requests[-4:]} == original
            release.set()
        assert len(clients) == 5 and all(cookie is None for _, _, cookie in requests)
        await owner.dispose()
        assert all(client.is_closed for client in clients)


@pytest.mark.asyncio
async def test_root_evicts_oldest_idle_connections_across_ids(tmp_path, clients):
    """五个 ID 各借四条，全局仅保留最近归还的四组。"""
    async with runtime(tmp_path, barrier=asyncio.Barrier(4)) as (state, _, driver, *_):
        snapshot = state.store.read_snapshot()
        endpoint = snapshot.connections["c"].endpoint
        revision = snapshot.revision
        for key in ("a1", "a2", "a3", "a4"):
            revision = state.store.add_connection(AddConnection(
                revision, key, key, "openai-compatible", endpoint, key, {"api_key": key},
            ))
            revision = state.store.add_model(AddModel(
                revision, key, key, "chat", key, ModelCapabilities(), CapabilitySources(),
            ))
        async with asyncio.timeout(15):
            for model_id in ("m", "a1", "a2", "a3", "a4"):
                await asyncio.gather(*(turn(state, model_id) for _ in range(4)))
        assert len(clients) == 20
        assert all(client.is_closed for client in clients[:4])
        assert all(not client.is_closed for client in clients[4:])
        await driver.dispose()
        assert all(client.is_closed for client in clients)


@pytest.mark.asyncio
async def test_revision_retires_idle_and_checked_out_clients(tmp_path, clients):
    async with runtime(tmp_path) as (state, _, *_rest):
        await asyncio.gather(turn(state), turn(state))
        async with state.execution("m", None) as active:
            descriptor = active.chat().descriptor
            await state.apply_change(UpdateConnection(descriptor.model_revision, "c", "renamed", "a"))
            assert sum(not client.is_closed for client in clients) == 1
        assert all(client.is_closed for client in clients)


@pytest.mark.asyncio
async def test_store_closes_usage_and_composition(tmp_path, monkeypatch):
    async with runtime(tmp_path) as (state, _, _, owner, _reload):
        log = CompositionLog(tmp_path / "composition.db")
        state.store.composition = log
        usage = CacheUsage(state.context, state.store, tmp_path / "usage.db")
        with track_connections(monkeypatch) as connections:
            for head in range(3):
                parts = {"tools": {"file": head}}
                await asyncio.to_thread(log.put, "call", parts)
                assert log.get(["call"]) == {"call": parts}
                assert log.first() is not None
                assert log.since("", 1) == [("call", parts)]
                usage._checkpoint.save({"s": head}, {}, [], frozenset())
            assert len(connections) == 3
        await owner.dispose()
        for db in connections:
            with pytest.raises(sqlite3.ProgrammingError):
                db.execute("SELECT 1")

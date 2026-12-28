"""从回环 /v1/models 经公共目录补全、Models 同步到真实 SQLite 和聊天绑定。"""
from contextlib import closing
import json
import sqlite3

from aiohttp import web
import pytest_asyncio

from agent.plugin_composition import CompositionRoot, FiberState, PluginRuntime
from plugins.models import modelsdev_catalog, plugin as models_plugin
from plugins.models.contract import CHAT_MODELS, MODEL_CATALOG, CapabilitySources, ModelCapabilities
from plugins.models.settings import MODEL_SETTINGS, AddConnection, SyncModels, UpdateModel
from plugins.openai_compatible import plugin as compatible


@pytest_asyncio.fixture(loop_scope="session")
async def discovery(tmp_path, monkeypatch):
    rows = []
    public = {"public": {"models": {"neon": {
        "limit": {"context": 1048576, "output": 8192},
        "modalities": {"input": ["text", "image"]},
        "reasoning": True, "reasoning_options": [{"type": "effort", "values": ["medium"]}],
    }}}}

    async def models(request):
        return web.json_response({"data": rows})

    async def catalog(request):
        return web.json_response(public)

    app = web.Application()
    app.router.add_get("/v1/models", models)
    app.router.add_get("/api.json", catalog)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 0).start()
    url = f"http://127.0.0.1:{runner.addresses[0][1]}"
    monkeypatch.setattr(modelsdev_catalog, "_REMOTE_URL", url + "/api.json")
    connection = AddConnection(0, "c", "local", "openai-compatible", url + "/v1", "a",
                               {"api_key": "placeholder"}, adopt_models=("gateway/neon",))
    monkeypatch.setattr(modelsdev_catalog, "_read_snapshot", lambda: public)
    root = CompositionRoot("discovery")

    async def mount(plugin):
        runtime = PluginRuntime(plugin.name, "test", tmp_path, tmp_path, tmp_path, {},
                                workspace_files=plugin.workspace_files)
        fiber = await root.mount(plugin.apply, name=plugin.name, inject=plugin.inject, runtime=runtime)
        assert fiber.state is FiberState.ACTIVE, fiber.error
        return fiber.context

    try:
        ctx = await mount(models_plugin)
        await mount(compatible)
        yield rows, connection, ctx.require(MODEL_SETTINGS), ctx.require(CHAT_MODELS), ctx.require(MODEL_CATALOG)
    finally:
        await root.dispose()
        await runner.cleanup()


async def test_provider_aliases_and_invalid_fields(discovery):
    rows, connection, settings, _, _ = discovery
    rows.extend([
        {"id": "gateway/neon", "context_window": False, "context_length": " 524288 ",
         "max_input_tokens": 123, "max_output_tokens": 0,
         "modalities": {"input": ["TEXT", "audio", "audio", None], "output": ["image"]},
         "reasoning_levels": [], "supported_reasoning_levels": [{"effort": "low"}, "high", "low", {}]},
        {"id": "other", "context_window": -1, "context_length": 1.5, "max_input_tokens": 4096,
         "max_output_tokens": "512", "modalities": ["text", "image"], "reasoning_levels": ["high"]},
        {"id": "bad", "context_window": 2**63, "context_length": "9" * 5000, "max_input_tokens": True,
         "max_output_tokens": "1.2", "modalities": {"output": ["image"]}, "reasoning_levels": [None, "", {}]},
        {"id": "skip", "supported_endpoints": ["/messages"], "context_window": 4096},
    ])
    first, second, bad = await settings.discover(connection)
    assert first.kind is None
    assert first.capabilities == ModelCapabilities(524288, 8192, ("text", "audio"),
                                                   supported_reasoning_efforts=("low", "high"))
    assert first.capability_sources.max_output_tokens.startswith("models.dev-remote@")
    assert second.capabilities == ModelCapabilities(4096, 512, ("text", "image"),
                                                    supported_reasoning_efforts=("high",))
    assert second.capability_sources == CapabilitySources("provider", "provider", "provider",
                                                          reasoning_efforts="provider")
    assert (bad.capabilities, bad.capability_sources) == (ModelCapabilities(), CapabilitySources())


async def test_sync_refreshes_provider_fields_and_preserves_user_values(discovery, tmp_path):
    rows, connection, settings, chat, catalog = discovery
    model = {"id": "gateway/neon"}
    rows.append(model)
    added = await settings.apply(connection)
    initial, = catalog.snapshot().models
    assert initial.capabilities.context_window == 1048576
    assert initial.capability_sources.context_window.startswith("models.dev-remote@")
    model.update(context_window=524288, context_length=999999, max_output_tokens=65536,
                 modalities=["text"], reasoning_levels=["high"])
    synced = await settings.apply(SyncModels(added.revision, "c"))
    assert synced.revision == added.revision + 1
    async with chat.execution(model_id=initial.model_id) as execution:
        bound = execution.chat().descriptor
        assert bound.capabilities == ModelCapabilities(524288, 65536, ("text",),
                                                        supported_reasoning_efforts=("high",))
        assert bound.capability_sources == CapabilitySources("provider", "provider", "provider",
                                                             reasoning_efforts="provider")
    with closing(sqlite3.connect(tmp_path / "model-registry.sqlite3")) as db:
        window, source, payload = db.execute(
            "SELECT context_window, context_window_source, capabilities_json FROM model_definitions"
        ).fetchone()
        assert (window, source) == (524288, "provider")
        stored = json.loads(payload)
        assert stored["source"] == "discovery"
        assert stored["capabilities"]["context_window"] == window
        assert stored["capability_sources"]["context_window"] == source

    # 服务商漏报时不能被公共目录放大；同来源的新值仍应生效。
    rows[0] = {"id": model["id"], "context_window": None}
    assert (await settings.apply(SyncModels(synced.revision, "c"))).revision == synced.revision
    rows[0] = model
    model["context_window"] = 262144
    changed = await settings.apply(SyncModels(synced.revision, "c"))
    assert catalog.snapshot().model(initial.model_id).capabilities.context_window == 262144

    edited = await settings.apply(UpdateModel(changed.revision, initial.model_id, 32768, None, True))
    model.update(context_window=131072, reasoning_levels=["low"])
    refreshed = await settings.apply(SyncModels(edited.revision, "c"))
    saved = catalog.snapshot().model(initial.model_id)
    assert saved.capabilities == ModelCapabilities(32768, None, ("text", "image"),
                                                   supported_reasoning_efforts=("low",))
    assert saved.capability_sources == CapabilitySources("user", "user", "user", reasoning_efforts="provider")
    assert (await settings.apply(SyncModels(refreshed.revision, "c"))).revision == refreshed.revision

"""聚合读取与旧单步路由共用相同的步骤和错误隔离边界。"""
import asyncio
from contextlib import nullcontext
from typing import cast
from unittest.mock import Mock

import httpx
import pytest
from fastapi import FastAPI
from starlette.types import ASGIApp

from agent.plugin_composition import DashboardContext, FiberState
from plugins.onboarding.dashboard import register
from plugins.ui.dashboard_host import LiveDashboardMiddleware


@pytest.mark.asyncio
async def test_snapshot_limits_concurrency_and_preserves_single_step() -> None:
    keys = [f"plugin/{index}" for index in range(13)]
    inflight = peak = 0
    calls: list[str] = []

    class Registry:
        async def catalog(self) -> dict[str, object]:
            return {"steps": [{"id": key} for key in keys], "groups": []}

        async def status(self, key: str):
            nonlocal inflight, peak
            calls.append(key)
            inflight += 1
            peak = max(peak, inflight)
            await asyncio.sleep(0)
            inflight -= 1
            if key == keys[1]:
                raise KeyError(key)
            if key == keys[2]:
                raise RuntimeError("private details")
            return {"enabled": True, "ready": True}

    class Context:
        def require(self, _key: object):
            return Registry()

    app = FastAPI()
    register(app, cast(DashboardContext, Context()))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test/api/dashboard/onboarding/") as client:
        response = await client.get("status")
        assert response.status_code == 200
        assert sorted(calls) == sorted(keys)
        assert peak == 3
        data = response.json()
        assert data["catalog"] == (await client.get("catalog")).json()
        assert list(data["statuses"]) == keys
        assert "private details" not in response.text
        assert all(data["statuses"][key]["fault"] for key in keys[1:3])
        assert data["statuses"][keys[-1]] == (await client.get("status/plugin/12")).json()
        assert (await client.get("status/plugin/1")).status_code == 404


@pytest.mark.asyncio
async def test_old_dashboard_rejects_missing_aggregate_but_serves_catalog() -> None:
    """同一份有效模块身份，旧版只登记目录与单步路由。"""
    app = FastAPI()
    ctx = Mock(generation_id="snapshot")
    ctx.fiber.state = FiberState.ACTIVE
    ctx.runtime_scope.side_effect = nullcontext
    ctx.read_scope.side_effect = nullcontext
    registry = Mock()
    module = Mock(plugin_id="onboarding", generation_id="generation")
    registry.catalog.return_value = Mock(identity="catalog", modules=(module,))

    @app.get("/api/dashboard/onboarding/catalog")
    async def catalog():
        return {"steps": [{"id": "a/b"}]}

    @app.get("/api/dashboard/onboarding/status/{key:path}")
    async def status(key: str):
        return {"key": key}

    registry.bindings.return_value = (Mock(
        plugin_id="onboarding", generation_id="generation", has_web=True,
        routes=app.routes, app=app, context=ctx,
    ),)
    middleware = LiveDashboardMiddleware(FastAPI(), ctx, registry)
    headers = {
        "X-Akashic-Web-Snapshot": "snapshot", "X-Akashic-Web-Catalog": "catalog",
        "X-Akashic-Web-Module": "onboarding", "X-Akashic-Web-Generation": "generation",
    }
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=cast(ASGIApp, middleware)), headers=headers,
                                 base_url="http://test/api/dashboard/onboarding/") as client:
        missing = await client.get("status")
        assert missing.status_code == 403
        assert missing.json() == {"code": "forbidden_contract"}
        assert (await client.get("catalog")).json() == {"steps": [{"id": "a/b"}]}
        assert (await client.get("status/a/b")).json() == {"key": "a/b"}
        stale = await client.get("catalog", headers={"X-Akashic-Web-Generation": "obsolete"})
        assert stale.status_code == 409

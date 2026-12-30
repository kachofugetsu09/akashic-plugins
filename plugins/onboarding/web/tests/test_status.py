"""聚合读取与旧单步路由共用相同的步骤和错误隔离边界。"""
import asyncio
from importlib import import_module
from typing import cast

import httpx
import pytest
from fastapi import FastAPI

from agent.plugin_composition import DashboardContext

# pytest 默认按独立文件收集没有 __init__.py 的目录。
__package__ = __package__ or "plugins.onboarding.web.tests"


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
    import_module("...dashboard", __package__).register(app, cast(DashboardContext, Context()))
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

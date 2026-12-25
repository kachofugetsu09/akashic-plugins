"""确认速度取自目标机能力，且只写入单次会话的命令行参数。"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from plugins.herdr.adapters import build_launch_args
from plugins.herdr.model_catalog import PROBE_SOURCE
from plugins.herdr.protocol import HerdrError
from plugins.herdr.service import HerdrService


def test_native_speeds_from_cache_and_model_list(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    models = [
        {"slug": "one", "service_tiers": [{"id": "priority"}], "additional_speed_tiers": ["ultrafast"]},
        {"slug": "two", "additional_speed_tiers": ["fast", "fast", "unknown", "ultrafast"]},
        {"slug": "three", "visibility": "hidden", "service_tiers": [{"id": "ultrafast"}]},
    ]
    (tmp_path / "models_cache.json").write_text(json.dumps({"models": models}))
    script: dict[str, Any] = {}
    exec(PROBE_SOURCE, script)
    actual = script["_read_codex_models_cache"]()
    assert [(m["id"], m["speeds"]) for m in actual] == [("one", ["fast"]), ("two", ["fast", "ultrafast"])]
    assert script["_codex_speeds"]({"serviceTiers": [{"id": "priority"}, {"id": "ultrafast"}]}) == ["fast", "ultrafast"]
    assert script["_codex_speeds"]({"additionalSpeedTiers": ["fast"]}) == ["fast"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("model", "speed", "effort"), [
    ("sol", "ultrafast", "low"),
    ("sol", "", "persistent"),
    ("", "fast", "low"),
    ("unknown", "fast", "low"),
    ("sol", "invalid", "low"),
])
async def test_unsupported_setting_does_not_leave_a_workspace(
    tmp_path: Path, model: str, speed: str, effort: str,
) -> None:
    svc = HerdrService(tmp_path)
    client = Mock(
        machine=svc.registry.get("local"), ensure_server=AsyncMock(), call=AsyncMock(),
        model_catalog=AsyncMock(return_value={"state": "ready", "models": [
            {"id": "sol", "efforts": ["low"], "speeds": ["fast"]},
        ]}),
    )
    svc._clients["local"] = client
    with pytest.raises(HerdrError) as failure:
        await svc.create_session(machine_id="local", cwd="/test", model=model, speed=speed, effort=effort)
    assert failure.value.code == "bad_request"
    client.ensure_server.assert_not_called()
    client.call.assert_not_called()


def test_spawn_and_resume_keep_speed_effort_and_permissions_separate(tmp_path: Path) -> None:
    svc = HerdrService(tmp_path)
    assert "service_tier" not in " ".join(build_launch_args("codex"))
    assert 'service_tier="default"' in build_launch_args("codex", speed="default")
    fast = build_launch_args("codex", "sol", "low", "plan", speed="ultrafast")
    assert 'service_tier="ultrafast"' in fast and 'model_reasoning_effort="low"' in fast
    assert "read-only" in fast and "on-request" in fast
    args = svc._build_resume_args("codex", "session", model="astra", effort="persistent", permission="plan", speed="fast")
    assert args[:2] == ["resume", "session"]
    assert 'service_tier="fast"' in args and 'model_reasoning_effort="persistent"' in args
    assert "read-only" in args and "on-request" in args

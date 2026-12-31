from __future__ import annotations

import asyncio
import shutil
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import pytest
from pydantic import ValidationError

from agent.plugin_composition import Context
from agent.plugin_composition.config_input import save_config
from agent.plugins.manager import PluginManager
from plugins.assistant_identity.contract import ASSISTANT_IDENTITY
from plugins.assistant_identity.plugin import Config
from plugins.channels.contract import CHANNEL_INPUT_V2, ChannelInboundMessage
from plugins.context.contract import MATERIALS_V4
from plugins.ledger.contract import ContentPart, Input, Message, Output
from plugins.models.contract import CHAT_MODELS, LLMResponse, ModelRequest
from plugins.operations.contract import OPERATIONS_V1
from plugins.prompt.text import (
    build_behavior_rules,
    build_identity,
    build_telegram_rendering_prompt,
    build_work_commentary_prompt,
)
from plugins.ui.contract import UI
from tests.fixtures.plugin_workspace import initialize_plugin_workspace
from tests.test_default_reply import application


@pytest.mark.parametrize("values", [
    {"work_commentary": "true"}, {"work_commentary": 1}, {"work_commentary": None}, {"extra": False},
])
def test_config_rejects_invalid_values(values: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        Config.model_validate(values)


def test_commentary_rules_keep_tool_and_delivery_boundaries() -> None:
    rules = build_work_commentary_prompt()
    assert "顺着当前人格" in rules
    assert "闲聊、一次就能查完、用户只要结果时，省略进度" in rules
    assert "同一次响应里紧接着实际调用工具" in rules
    assert "不加 `<partial_answer>`" in rules


def _input(seq: int, channel: str | None = "akashic", *, author: str = "user", source: str = "conversation") -> Message:
    parts = []
    if channel is not None:
        parts.append(ContentPart("channel.origin", {"channel": channel, "sender": "sender", "chat_id": "chat"}))
    parts.append(ContentPart("text", "查一下"))
    return Message(str(seq), "session", seq, datetime.now(UTC), author, source, Input(tuple(parts)))


async def _prompt(ctx: Context, *messages: Message, source: str = "conversation") -> str:
    async with ctx.require(MATERIALS_V4).bind() as view:
        data = await view.prepare(messages, source)
    return str(data["system_prompt"])


def _copy_plugins(sources: Path, *names: str) -> None:
    for name in names:
        shutil.copytree(
            Path(__file__).resolve().parents[2] / "plugins" / name, sources / name,
            ignore=shutil.ignore_patterns("__pycache__", "node_modules", "web_module.*"),
        )
        if name in {"assistant_identity", "plugin_settings"}:
            # Python CI 不构建前端，UI 注册只需合法入口。
            (sources / name / "web_module.js").write_text("export function activate() {}\n", encoding="utf-8")


@asynccontextmanager
async def _runtime(tmp_path: Path, *, settings: bool = False, enabled: bool = False) -> AsyncIterator[tuple[Context, str]]:
    workspace = tmp_path / "workspace"
    initialize_plugin_workspace(workspace)
    save_config(workspace / "plugin-data/context-builtin", {"prompt_sources": {"default_prompt": "prompt"}})
    if enabled:
        save_config(workspace / "plugin-data/assistant_identity-builtin", {"work_commentary": True})
    veda = workspace / "memory/VEDA.md"
    veda.parent.mkdir(exist_ok=True)
    original = "自定义人格\r\n".encode()
    veda.write_bytes(original)
    baseline = "\n\n".join(("自定义人格", build_identity(workspace=workspace), build_behavior_rules()))

    sources = tmp_path / "plugins"
    _copy_plugins(sources, "context", "prompt")
    if enabled or settings:
        _copy_plugins(sources, "assistant_identity")
    if settings:
        _copy_plugins(sources, "ui")
    host = PluginManager([sources], workspace=workspace, installed_cache_root=tmp_path / "cache")
    await host.load_all()
    try:
        root = host.live_root
        assert root is not None
        yield root.context, baseline
        assert veda.read_bytes() == original
    finally:
        await host.terminate_all()


@pytest.mark.asyncio
async def test_default_prompt_without_identity_or_settings_service(tmp_path: Path) -> None:
    async with _runtime(tmp_path) as (ctx, baseline):
        assert (await _prompt(ctx, _input(1))).encode() == baseline.encode()
        assert await _prompt(ctx, _input(2, "telegram")) == baseline + build_telegram_rendering_prompt()


@pytest.mark.asyncio
async def test_only_latest_user_input_for_same_source_affects_cached_prompt(tmp_path: Path) -> None:
    async with _runtime(tmp_path, enabled=True) as (ctx, baseline):
        user = _input(1)
        enabled = baseline + build_work_commentary_prompt()
        assert enabled != baseline
        assert await _prompt(ctx, user) == enabled
        for channel in ("telegram", "telegram_bot"):
            assert await _prompt(ctx, user, _input(2, channel)) == baseline + build_telegram_rendering_prompt()
        for channel in ("qq", "akashic_other", None):
            assert await _prompt(ctx, user, _input(2, channel)) == baseline
        for author in ("automatic", "schedule", "wakeup", "self-cli"):
            assert await _prompt(ctx, user, _input(2, author=author)) == baseline
        for source in ("job", "subagent"):
            other = _input(2, source=source)
            assert await _prompt(ctx, user, other, source=source) == baseline
            assert await _prompt(ctx, user, _input(2, "qq", source=source)) == enabled
            assert await _prompt(ctx, other) == baseline
        assert await _prompt(ctx) == baseline
        assert await _prompt(ctx, user) == enabled


@pytest.mark.asyncio
async def test_toggle_and_clear_without_declarative_forms_service(tmp_path: Path) -> None:
    async with _runtime(tmp_path, settings=True) as (ctx, baseline):
        ui = ctx.require(UI)
        key = "assistant_identity"
        current = await ui.configurations()[key].read()
        assert current["values"] == {}
        assert await _prompt(ctx, _input(1)) == baseline
        for i, value in enumerate((True, None, True, "  ", True, False)):
            request_id = f"commentary-{i}"
            await ui.configurations()[key].save(request_id, str(current["input_ref"]), {"work_commentary": value})
            async with asyncio.timeout(10):
                while True:
                    await asyncio.sleep(0.01)
                    settings = ui.configurations().get(key)
                    if settings is None:
                        continue
                    receipt = settings.receipt(request_id)
                    assert receipt["state"] != "failed", receipt
                    if receipt["state"] == "active":
                        break
            current = await settings.read()
            assert current["values"] == ({"work_commentary": value} if isinstance(value, bool) else {})
            expected = baseline + build_work_commentary_prompt() if value is True else baseline
            assert await _prompt(ctx, _input(1)) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("initial", [False, True])
async def test_self_save_during_reply_keeps_other_model_requests_complete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, initial: bool,
) -> None:
    def install(sources: Path) -> None:
        _copy_plugins(sources, "prompt", "assistant_identity", "ui", "plugin_settings", "operations")
        for path in ("commands/plugin_ui.js", "conversation/plugin_ui.js", "reply/web_module.js"):
            (sources / path).write_text("export function activate() {}\n", encoding="utf-8")
        (sources / "conversation/plugin_ui.css").write_text("/* fixture */\n", encoding="utf-8")
        data = tmp_path / "workspace/plugin-data"
        save_config(data / "context-builtin", {"prompt_sources": {"default_prompt": "prompt"}})
        save_config(data / "assistant_identity-builtin", {
            "name": "小月", "expose_on_login": True, "work_commentary": initial,
        })

    async with application(tmp_path, replying=True, extra_sources=install) as (log, host), asyncio.timeout(20):
        ctx = host.live_root.context
        accept = ctx.require(CHANNEL_INPUT_V2)
        ops = ctx.require(OPERATIONS_V1)
        requests: asyncio.Queue[ModelRequest] = asyncio.Queue()
        release = asyncio.Event()
        workspace = tmp_path / "workspace"
        baseline = "\n\n".join((
            (workspace / "memory/VEDA.md").read_text(encoding="utf-8").strip(),
            build_identity(workspace=workspace, assistant_name="小月"), build_behavior_rules(),
        ))

        async def complete(request: ModelRequest) -> LLMResponse:
            requests.put_nowait(request)
            if any(m["role"] == "user" and "HOLD_SESSION_A_MARKER" in str(m["content"]) for m in request.messages):
                await release.wait()
            return LLMResponse("finished")

        async with ctx.require(CHAT_MODELS).execution() as execution:
            monkeypatch.setattr(cast(Any, execution.chat())._driver, "complete", complete)

        async def wait_done(session_id: str) -> None:
            def finished() -> bool:
                snap = log.reader(session_id).snapshot()
                return bool(snap and isinstance(snap[-1].body, Output) and snap[-1].body.finish == "complete")

            if finished():
                return
            async for _ in log.catalog().follow():
                if finished():
                    return

        async def check(channel: str, room: str, enabled: bool, *, wait_complete: bool = True) -> None:
            session_id = f"{channel}:{room}"
            await accept(session_id, room, ChannelInboundMessage(
                channel, "user", room, room, datetime.now(UTC), {},
            ))
            request = await requests.get()
            system = "\n".join(str(m["content"]) for m in request.messages if m["role"] == "system")
            assert baseline in system
            assert room in str(request.messages)
            for marker in ("## 当前环境", "request_time:", "today:", "channel_origin:"):
                assert marker in str(request.messages), marker
            assert (build_telegram_rendering_prompt() in system) == (channel == "telegram")
            assert (build_work_commentary_prompt() in system) == (channel == "akashic" and enabled)
            if wait_complete:
                await wait_done(session_id)

        try:
            await check("akashic", "HOLD_SESSION_A_MARKER", initial, wait_complete=False)
            key = ["--key", "assistant_identity"]
            shown = await ops.invoke(["settings", "show", *key], actor="agent", session_id="akashic:HOLD_SESSION_A_MARKER")
            assert shown.ok, shown.summary
            # 刻意延长身份服务的排空窗口，确保 B 真正在换代中发出请求并先于 A 完成。
            with ctx.borrow(ASSISTANT_IDENTITY) as old:
                assert old is not None
                payload = '{"work_commentary":null}' if initial else '{"work_commentary":true}'
                saved = await ops.invoke([
                    "settings", "save", *key, "--request_id", "toggle",
                    "--expected_input", str(shown.data["input_ref"]), "--values", payload,
                ], actor="agent", session_id="akashic:HOLD_SESSION_A_MARKER")
                assert saved.ok, saved.summary
                while ctx.get(ASSISTANT_IDENTITY) is not None:
                    await asyncio.sleep(0.01)
                # 换代空档保留显示名称，进度偏好保守关闭。
                await check("akashic", "换代中", False)
                await check("telegram", "换代中TG", False)

            # A 仍在等模型，配置必须已经可以独立生效。
            while True:
                receipt = await ops.invoke(["settings", "receipt", *key, "--request_id", "toggle"], actor="agent")
                assert receipt.data.get("state") != "failed", receipt
                if receipt.ok and receipt.data["state"] == "active":
                    break
                await asyncio.sleep(0.01)
            assert ctx.require(ASSISTANT_IDENTITY).expose_on_login()
            await check("akashic", "生效后", not initial)
            await check("telegram", "生效后TG", not initial)
            # 专用 identity set 改名不得误清 work_commentary，且改名换代期间不得短暂复活旧开启值。
            if not initial:
                renamed = await ops.invoke(
                    ["identity", "set", "--name", "小月2"],
                    actor="agent", session_id="akashic:HOLD_SESSION_A_MARKER", request_id="rename-after-toggle",
                )
                assert renamed.ok, renamed.summary
                while True:
                    rec = await ops.invoke(["identity", "receipt", "--request_id", "rename-after-toggle"], actor="agent")
                    assert rec.data.get("state") != "failed", rec
                    if rec.ok and rec.data["state"] == "active":
                        break
                    await asyncio.sleep(0.01)
                assert ctx.require(ASSISTANT_IDENTITY).name() == "小月2"
                assert ctx.require(ASSISTANT_IDENTITY).work_commentary() is True
                # 改回原名以便后续沿用 baseline 断言。
                restored = await ops.invoke(
                    ["identity", "set", "--name", "小月"],
                    actor="agent", session_id="akashic:HOLD_SESSION_A_MARKER", request_id="rename-restore",
                )
                assert restored.ok, restored.summary
                while True:
                    rec = await ops.invoke(["identity", "receipt", "--request_id", "rename-restore"], actor="agent")
                    assert rec.data.get("state") != "failed", rec
                    if rec.ok and rec.data["state"] == "active":
                        break
                    await asyncio.sleep(0.01)
                assert ctx.require(ASSISTANT_IDENTITY).work_commentary() is True
        finally:
            release.set()
        await wait_done("akashic:HOLD_SESSION_A_MARKER")
        await check("akashic", "任务结束后", not initial)

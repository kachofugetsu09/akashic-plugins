from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncGenerator, Mapping
from contextlib import asynccontextmanager
from typing import cast

from agent.plugin_composition import Context, RUNTIME_STARTED, RUNTIME_STOPPING, stop_spawned
from plugins.assets.contract import INSTALLED_ASSETS
from plugins.ledger.contract import BINDINGS
from plugins.ledger.contract import MESSAGE_CATALOG, MESSAGE_WRITERS, OWNER_STATE
from agent.plugin_composition.plugin_updates import PLUGIN_UPDATES, UpdateStatus
from .inputs import CONTENT
from .inputs import DELIVERY, INPUT_ORIGIN
from .inputs import DELIVERY_SENDERS
from .inputs import TOOLS
from plugins.ledger.contract import ContentPart, Output, json_value

from .native import ORIGINS, register_origin
from .tool import Destination, InstallPlugin, InstallInput, decode_request

logger = logging.getLogger(__name__)
api_version = 3
name = "plugin_update"
version = "1.0.0"
desc = "安装插件并在 selection accepted 或 active/failed 后用原渠道报告结果"
inject = (
    INSTALLED_ASSETS,
    CONTENT,
    INPUT_ORIGIN,
    PLUGIN_UPDATES,
    TOOLS,
    BINDINGS,
    OWNER_STATE,
    MESSAGE_CATALOG,
    MESSAGE_WRITERS,
    DELIVERY,
    DELIVERY_SENDERS,
)


def _event(status: UpdateStatus) -> str | None:
    if status.state in {"active", "failed", "restart_required", "superseded"}:
        return status.state
    info = getattr(status, "handoff", None)
    if status.state == "accepted" and info and (info.get("timed_out") or info.get("overdue")):
        return "waiting"
    return None


def result_message_id(identity: str, status: UpdateStatus) -> str:
    """旧 active/failed 标识不变。等待提醒与最终结算各有一个固定标识。"""
    if (event := _event(status)) is None:
        raise ValueError(f"插件更新尚无可报告的结果: {status.state}")
    return identity + ":result-" + event


def _text(identity: str, event: str, status: UpdateStatus) -> str:
    # 投递正文不包含安装源、异常正文、命令、会话或地址。
    detail = {
        "active": "已恢复并激活" if getattr(status, "previous_error", "") else "已激活",
        "failed": "更新失败，请核对更新状态后再决定是否重试",
        "waiting": "更新已受理，仍在等待旧调用释放。宿主会自动继续，当前调用可以结束",
        "restart_required": "新版本已选中，公共合同变化需要下次启动才能生效",
        "superseded": "本次更新已被后续选择取代",
    }[event]
    return f"插件 {status.plugin_id} {detail}。查询命令为 plugin-status {identity}"


async def apply(ctx: Context) -> None:
    """Register install and report durable runtime outcomes."""
    _ = await ctx.require(INSTALLED_ASSETS).register(ctx, "skills", "skills")
    await register_origin(ctx)
    watcher: asyncio.Task[None] | None = None
    catalog = ctx.require(TOOLS)
    _ = await catalog.declare_group(ctx, description=desc)

    @asynccontextmanager
    async def open_tool(state: Mapping[str, object]) -> AsyncGenerator[InstallPlugin]:
        if any(not isinstance(value, str) or not value for value in state.values()):
            raise ValueError("原更新 binding 缺少有效发送者引用")
        yield InstallPlugin(ctx, cast(Mapping[str, str], state))

    def capture(configuration: Mapping[str, object]) -> Mapping[str, object]:
        if configuration:
            raise ValueError("plugin_install 不接收 binding 配置")
        return ctx.require(DELIVERY_SENDERS).bind_all(ctx.require(BINDINGS))

    _ = await catalog.register(
        ctx,
        name="plugin_install",
        description="安装或更新插件；selection accepted 后由宿主继续挂载并报告 active/failed",
        parameters=InstallInput.model_json_schema(),
        open=open_tool,
        capture=capture,
        idempotent=False,
        icon="package-plus",
    )
    async def report(identity: str, request: Destination, status: UpdateStatus, event: str) -> None:
        """Send one durable result without overwriting historical result messages."""
        async with ctx.runtime_scope():
            message_id = result_message_id(identity, status)
            delivery = ctx.require(DELIVERY).open(ctx)
            reader = ctx.require(MESSAGE_CATALOG).reader(request.session_id)
            previous = await reader.read_async(lambda snapshot: snapshot.get(message_id))
            if previous is None:
                body = Output((ContentPart("text", _text(identity, event, status)),), "complete")
                writer = ctx.require(MESSAGE_WRITERS).bind(ctx, author="plugin_update", source="plugin_update",
                    body_types=(Output,), content={"text": ctx.require(CONTENT).check_text})(request.session_id)
                try:
                    sinks = () if request.sink is None else (request.sink,)
                    _, selected = await delivery.publish_async(writer, message_id, body, sinks, passive=True)
                finally:
                    writer.expire()
            else:
                # 正文与首次选路原子提交。重启只读原选路，绝不依据现在的渠道补写。
                selected = delivery.selection(message_id)
                if (not isinstance(previous.body, Output) or previous.author != "plugin_update"
                        or selected is None or selected.session_id != request.session_id):
                    raise ValueError("找不到匹配的原插件更新报告和投递选择")
            for sink in selected.sinks:
                prior = delivery.receipt(message_id, sink)
                if prior is not None and prior.status == "delivered":
                    continue
                receipt = await delivery.send(message_id, sink)
                if receipt.status != "delivered":
                    _ = ctx.report_incident("update.delivery", f"更新 {identity} 报告未确认送达，状态为 {receipt.status}")

    async def follow() -> None:
        """通知只驱动读取；没有持久执行队列、父 Turn barrier 或恢复后重跑。"""
        changed = asyncio.Event()
        active: set[str] = set()
        dirty: set[str] = set()
        reported: set[tuple[str, str]] = set()

        async def changes() -> None:
            async for _ in ctx.require(PLUGIN_UPDATES).changes(ctx):
                dirty.update(active)
                changed.set()

        async def run(identity: str, request: Destination, status: UpdateStatus, event: str) -> None:
            try:
                await report(identity, request, status, event)
            except Exception:
                # 保留原请求和领域回执；一个报告失败不抹掉其他已提交更新。
                logger.exception("插件更新来源未完成 update=%s", identity)
                _ = ctx.report_incident("update.report", f"更新 {identity} 报告未完成")
            else:
                reported.add((identity, event))
            finally:
                active.remove(identity)
                # 仅当投递期间收到新事实才需要补读，报告成功或失败本身都不会触发重扫。
                if identity in dirty:
                    dirty.remove(identity)
                    changed.set()

        async with asyncio.TaskGroup() as group:
            _ = group.create_task(changes())
            while True:
                _ = await changed.wait()
                changed.clear()
                async with ctx.runtime_scope():
                    updates = ctx.require(PLUGIN_UPDATES)
                    state = ctx.require(OWNER_STATE)
                    for native, store in ((False, state.open(ctx)), (True, state.open_scoped(ctx, ORIGINS))):
                        for identity, record in store.list():
                            if identity in active or (identity, "active") in reported:
                                continue
                            try:
                                status = updates.read(ctx, identity)
                                if status is None or (event := _event(status)) is None or (identity, event) in reported:
                                    continue
                                request = (Destination.model_validate(json_value(record.value))
                                           if native else decode_request(record.value))
                            except Exception:
                                logger.exception("插件更新回执读取失败 update=%s", identity)
                                _ = ctx.report_incident("update.read", f"更新 {identity} 回执读取失败")
                                continue
                            active.add(identity)
                            _ = group.create_task(run(identity, request, status, event))

    async def start(_event: object) -> None:
        nonlocal watcher
        watcher = await ctx.spawn(follow(), name="plugin-updates")

    async def stop(_event: object) -> None:
        await stop_spawned(watcher)

    _ = await ctx.on(RUNTIME_STARTED, start)
    _ = await ctx.on(RUNTIME_STOPPING, stop)

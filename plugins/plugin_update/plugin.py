from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from functools import partial
from itertools import batched
from typing import cast

from agent.plugin_composition import Context, RUNTIME_STARTED, RUNTIME_STOPPING, stop_spawned
from core.common.file_io import run_file_io
from plugins.assets.contract import INSTALLED_ASSETS
from plugins.ledger.contract import BINDINGS
from plugins.ledger.contract import MESSAGE_CATALOG, MESSAGE_WRITERS, OWNER_STATE
from agent.plugin_composition.plugin_updates import PLUGIN_UPDATES, UpdateStatus
from .inputs import CONTENT
from .inputs import DELIVERY, INPUT_ORIGIN
from .inputs import DELIVERY_SENDERS
from .inputs import TOOLS
from plugins.ledger.contract import ContentPart, Output, OwnerRecord, json_value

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
    if getattr(status, "disabled_reason", ""):
        if event == "superseded":
            detail = "已安装但未启用，前置条件未满足。补齐条件后可重新启用"
        elif event == "waiting":
            detail = "已安装但未启用，前置条件未满足。仍在等旧调用结束，当前调用可以结束"
    if event == "failed" and getattr(status, "landed", False):
        detail = "更新失败，制品已安装，请检查运行时应用或清理结果"
    return f"插件 {status.plugin_id} {detail}。查询命令为 plugin-status {identity}"


async def apply(ctx: Context) -> None:
    """Register install and report durable runtime outcomes."""
    _ = await ctx.require(INSTALLED_ASSETS).register(ctx, "skills", "skills")
    # 旧宿主的 changes() 不携带 ID。只跟踪本代新登记的请求和启动时仍需观察的结果。
    legacy: set[str] | None = None if hasattr(ctx.require(PLUGIN_UPDATES), "change_batches") else set()
    await register_origin(ctx, legacy=legacy)
    watcher: asyncio.Task[None] | None = None
    catalog = ctx.require(TOOLS)
    _ = await catalog.declare_group(ctx, description=desc)

    @asynccontextmanager
    async def open_tool(state: Mapping[str, object]) -> AsyncGenerator[InstallPlugin]:
        if any(not isinstance(value, str) or not value for value in state.values()):
            raise ValueError("原更新 binding 缺少有效发送者引用")
        yield InstallPlugin(ctx, cast(Mapping[str, str], state), legacy=legacy)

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
            if event == "superseded" and not getattr(status, "disabled_reason", ""):
                # 已经交付成功的安装以后也会被换版或停用。历史查询反映当前选择，
                # 原会话不再为后续操作收到另一份终态。未完成的原选路由 pending() 补投。
                success = await reader.read_async(lambda snapshot: snapshot.get(identity + ":result-active"))
                if success is not None and success.author == "plugin_update" and isinstance(success.body, Output):
                    return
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
        """先订阅再补查，后续只读变更的 ID、恢复输入与读写未完成的请求。"""
        updates = ctx.require(PLUGIN_UPDATES)
        changes = getattr(updates, "change_batches", updates.changes)
        read_many = getattr(updates, "read_many", None)
        recover: dict[str, set[str]] = {}
        retry: set[str] = set()
        resume_pending = True
        # 同一请求的等待提醒、失败、恢复依次交付。限制积压任务数，慢发送者不占读取许可。
        running: dict[str, asyncio.Task[None]] = {}
        slots = asyncio.Semaphore(8)

        async def submit(identity: str, work: Callable[[], Awaitable[None]]) -> None:
            await slots.acquire()
            previous = running.get(identity)

            async def deliver() -> None:
                nonlocal resume_pending
                try:
                    if previous is not None:
                        await previous
                    await work()
                except Exception:
                    # 本次可能已经提交原选路。下次有变化时还要查原效果，即使此时安装已恢复。
                    resume_pending = True
                    retry.add(identity)
                    logger.exception("插件更新来源未完成 update=%s", identity)
                    _ = ctx.report_incident("update.report", f"更新 {identity} 报告未完成")
                finally:
                    if running.get(identity) is asyncio.current_task():
                        del running[identity]
                    slots.release()

            running[identity] = group.create_task(deliver())

        async def resume(message_id: str, sink: str) -> None:
            async with ctx.runtime_scope():
                delivery = ctx.require(DELIVERY).open(ctx)
                receipt = await delivery.send(message_id, sink)
                if receipt.status != "delivered":
                    _ = ctx.report_incident("update.delivery", f"原报告 {message_id} 未确认送达，状态为 {receipt.status}")

        async def process(records: dict[str, tuple[bool, OwnerRecord]]) -> None:
            if not records:
                return
            async with ctx.runtime_scope():
                if read_many is not None:
                    try:
                        statuses: dict[str, UpdateStatus] = await read_many(ctx, tuple(records))
                    except Exception as error:
                        if len(records) > 1 and isinstance(error, ValueError):
                            # 一条损坏记录不能阻塞同批其他回执。
                            items = list(records.items())
                            mid = len(items) // 2
                            await process(dict(items[:mid]))
                            await process(dict(items[mid:]))
                            return
                        retry.update(records)
                        logger.exception("插件更新回执批量读取失败")
                        _ = ctx.report_incident("update.read", "更新回执批量读取失败")
                        return
                else:
                    statuses = {}
                    for identity in records:
                        try:
                            if (status := updates.read(ctx, identity)) is not None:
                                statuses[identity] = status
                        except Exception:
                            retry.add(identity)
                            logger.exception("插件更新回执读取失败 update=%s", identity)
                            _ = ctx.report_incident("update.read", f"更新 {identity} 回执读取失败")
            for identity, status in statuses.items():
                if legacy is not None:
                    if status.state in {"accepted", "restart_required"} or (
                        status.input_ref is not None and status.state in {"failed", "unknown"}
                    ):
                        legacy.add(identity)
                    else:
                        legacy.discard(identity)
                elif status.input_ref is not None and status.state in {"failed", "unknown", "restart_required"}:
                    recover.setdefault(status.input_ref, set()).add(identity)
                if (event := _event(status)) is None:
                    continue
                native, record = records[identity]
                try:
                    request = (Destination.model_validate(json_value(record.value))
                               if native else decode_request(record.value))
                except Exception:
                    logger.exception("插件更新来源读取失败 update=%s", identity)
                    _ = ctx.report_incident("update.read", f"更新 {identity} 来源读取失败")
                    continue
                await submit(identity, partial(report, identity, request, status, event))

        async with asyncio.TaskGroup() as group:
            first = True
            async for batch in changes(ctx):
                async with ctx.runtime_scope():
                    state = ctx.require(OWNER_STATE)
                    stores = (state.open(ctx), state.open_scoped(ctx, ORIGINS))
                if resume_pending:
                    try:
                        async with ctx.runtime_scope():
                            pending = await run_file_io(ctx.require(DELIVERY).open(ctx).pending)
                    except Exception:
                        logger.exception("读取未完成的原投递失败")
                        _ = ctx.report_incident("update.read", "读取未完成的原投递失败")
                    else:
                        resume_pending = False
                        for message_id, sink in pending:
                            # 即使更新已经恢复，也要补完崩溃前已提交的上一份原选路。
                            identity, _, _ = message_id.rpartition(":result-")
                            await submit(identity, partial(resume, message_id, sink))
                if first or (batch is None and legacy is None):
                    # 首次订阅或合并通知溢出，按键倒序翻页。
                    first = False
                    recover.clear()
                    retry.clear()
                    limit = 64 if read_many is not None else 8
                    for native, store in zip((False, True), stores, strict=True):
                        stop = "\U0010ffff"
                        while True:
                            try:
                                async with ctx.runtime_scope():
                                    rows = await run_file_io(partial(store.scan, start="", stop=stop, limit=limit))
                            except Exception:
                                first = True
                                logger.exception("插件更新来源分页读取失败")
                                _ = ctx.report_incident("update.read", "更新来源读取中断，将在下次变化时补查")
                                break
                            await process({key: (native, row) for key, row in rows})
                            if len(rows) < limit:
                                break
                            stop = rows[-1][0]
                else:
                    keys = retry.copy()
                    retry.clear()
                    if legacy is not None:
                        keys.update(legacy)
                    else:
                        for ref in batch.ready_inputs:
                            keys.update(recover.pop(ref, ()))
                        keys.update(batch.update_ids)
                    for page in batched(keys, 64):
                        records: dict[str, tuple[bool, OwnerRecord]] = {}
                        async with ctx.runtime_scope():
                            for key in page:
                                try:
                                    for native, store in zip((False, True), stores, strict=True):
                                        if (row := await store.read_committed_async(key)) is not None:
                                            records[key] = (native, row)
                                            break
                                except Exception:
                                    retry.add(key)
                                    logger.exception("插件更新来源读取失败 update=%s", key)
                                    _ = ctx.report_incident("update.read", f"更新 {key} 来源读取失败")
                        await process(records)

    async def start(_event: object) -> None:
        nonlocal watcher
        watcher = await ctx.spawn(follow(), name="plugin-updates")

    async def stop(_event: object) -> None:
        await stop_spawned(watcher)

    _ = await ctx.on(RUNTIME_STARTED, start)
    _ = await ctx.on(RUNTIME_STOPPING, stop)

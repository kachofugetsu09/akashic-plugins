"""原生安装请求只保存原会话和固定发送选择。"""
from __future__ import annotations

from collections.abc import Mapping

from agent.plugin_composition import Context
from agent.plugin_composition.plugin_updates import PLUGIN_UPDATES
from plugins.ledger.contract import BINDINGS, MESSAGE_CATALOG, OWNER_STATE, Output, ToolCall

from .inputs import DELIVERY_SENDERS, INPUT_ORIGIN, TOOLS
from .tool import Destination, SinkInput

ORIGINS = "native-updates"


async def register_origin(ctx: Context, *, legacy: set[str] | None = None) -> None:
    """只有支持调用证明的宿主提供登记口；旧宿主的工具安装照常工作。"""
    register = getattr(ctx.require(PLUGIN_UPDATES), "register_origin", None)
    if register is None:
        return

    async def bind(identity: str, issuer: str, session: str, message: str, index: int) -> bool:
        reader = ctx.require(MESSAGE_CATALOG).reader(session)
        call = await reader.read_async(lambda snapshot: snapshot.get(message))
        if (call is None or call.session_id != session or not isinstance(call.body, Output)
                or not 0 <= index < len(call.body.parts)):
            return False
        part = call.body.parts[index]
        if not isinstance(part, ToolCall):
            return False
        bindings = ctx.require(BINDINGS)
        tool = bindings.describe(part.binding_id, TOOLS).get("tool")
        if not isinstance(tool, Mapping) or tool.get("owner") != issuer:
            return False
        # 同来源后来的输入也不能改写调用时的地址。
        route = ctx.require(INPUT_ORIGIN)(reader, call.source, through_seq=call.seq)
        sink = None
        if route is not None:
            name, address = route
            try:
                sender = ctx.require(DELIVERY_SENDERS).bind(name, bindings)
            except KeyError:
                _ = ctx.report_incident("update.origin", f"更新 {identity} 找不到原发送者，只记录在原会话")
            else:
                sink = SinkInput(name=name, binding_id=sender, address=address)
        target = Destination(session_id=session, sink=sink).model_dump(mode="json")
        store = ctx.require(OWNER_STATE).open_scoped(ctx, ORIGINS)
        _ = await store.transact_async(lambda tx: tx.save(identity, target, expected_version=None))
        if legacy is not None:
            legacy.add(identity)
        return True

    await register(ctx, bind)

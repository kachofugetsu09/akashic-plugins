"""值班 Loop 直接调用与状态查询工具。"""
from __future__ import annotations

import json
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Literal, cast

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from agent.plugin_composition import Context
from plugins.ledger.contract import ContentPart
from plugins.tools.contract import TOOLS, CallSource, Result, ToolRef

from .runtime import Runtime
from .settings import Config


class WatchLoopArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["list", "run", "status"] = Field(
        description="list 列出全部后台 Loop 与最近运行统计；run 直接触发指定 Loop；status 查看当前是否在跑及各 Loop 最新结果",
    )
    name: str = Field(
        default="",
        description=(
            "action=run 时必填：任意已启用的 Loop 名称（如 curate、explore、memory、meta 或自定义 Loop），"
            "也可传 loops 按序跑完整条链，或 inbox / question"
        ),
    )


def _caller_session_id(source: CallSource | None) -> str:
    if source is None or not source.messages:
        return ""
    return str(source.messages[-1].session_id or "")


class WatchLoopTool:
    """直接列出、查看状态或按名触发值班后台 Loop。"""

    def __init__(self, runtime: Runtime, config: Config) -> None:
        self._runtime = runtime
        self._config = config
        self.idempotent = False

    async def prepare(
        self, arguments: Mapping[str, object], source: CallSource | None = None,
    ) -> Mapping[str, object] | str:
        try:
            parsed = WatchLoopArgs.model_validate(dict(arguments))
        except ValidationError as error:
            return f"参数错误：{error}"
        if parsed.action == "run":
            if not parsed.name.strip():
                return "参数错误：action=run 时必须提供 name（如 curate、explore、memory、meta、loops、inbox 或 question）"
            caller = _caller_session_id(source)
            if caller.startswith("programmatic:watch-"):
                return "错误：后台值班回合内不可递归触发 Loop"
        return parsed.model_dump()

    async def invoke(self, key: str, arguments: Mapping[str, object]) -> Result:
        parsed = WatchLoopArgs.model_validate(dict(arguments))
        now = datetime.now(self._runtime.zone)

        if parsed.action in ("list", "status"):
            payload = await self._runtime.loop_status(now)
            return Result("success", (ContentPart("text", json.dumps(payload, ensure_ascii=False, indent=2)),))

        resolved, err = await self._runtime.validate_run_target(parsed.name, now)
        if err is not None or resolved is None:
            return Result("error", (ContentPart("text", err or "错误：无效的目标"),))

        state = await self._runtime.kick(resolved)
        status_info = await self._runtime.loop_status(now)
        out = {
            "status": state,
            "name": resolved,
            "busy": status_info["busy"],
            "running_kind": status_info["running_kind"],
            "running_since": status_info["running_since"],
            "running_run_id": status_info["running_run_id"],
            "running_session_id": status_info["running_session_id"],
            "note": (
                "已后台启动，运行过程与结果会写入 watch/log/、watch/journal/ 与 watch/loop_ledger.md；"
                "可用 watch_loop(action='status') 查看是否完成、对应 run_id 与 session_id。"
                if state == "started"
                else "拒绝启动：当前已有后台回合在运行，请稍后重试或用 watch_loop(action='status') 查看进度。"
            ),
        }
        return Result(
            "success" if state == "started" else "error",
            (ContentPart("text", json.dumps(out, ensure_ascii=False, indent=2)),),
        )

    async def query(self, key: str) -> Result | None:
        return None


async def register_watch_tools(
    ctx: Context,
    runtime: Runtime,
    config: Config,
    *,
    description: str,
) -> ToolRef:
    """声明值班工具组并注册 watch_loop 直接调用入口。"""
    tools = ctx.require(TOOLS)
    await tools.declare_group(ctx, description=description, icon="eye")

    @asynccontextmanager
    async def open_tool(_options: Mapping[str, object]) -> AsyncIterator[WatchLoopTool]:
        yield WatchLoopTool(runtime, config)

    return await tools.register(
        ctx,
        name="watch_loop",
        description=(
            "直接管理与调用值班后台 Loop：list 列出全部内置/自定义 Loop 及最近运行统计；"
            "run 按名称直接后台触发任意已启用 Loop（curate、explore、memory、meta 或自定义 Loop），"
            "或传 loops 顺序跑完整条链，或 inbox / question；status 查询当前是否在运行及各 Loop 最新会话与产出。"
        ),
        parameters=cast(Mapping[str, object], WatchLoopArgs.model_json_schema()),
        open=open_tool,
        idempotent=False,
    )

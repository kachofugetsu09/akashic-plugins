"""值班 Loop 直接调用与状态查询工具。"""
from __future__ import annotations

import json
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Literal, cast

from agent.plugin_composition import Context
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from plugins.ledger.contract import ContentPart
from plugins.tools.contract import TOOLS, CallSource, Result, ToolRef

from .runtime import Runtime
from .sessions import SessionExplorer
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


class WatchSessionsArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["list", "read"] = Field(
        description="list 列出近期可学习的 Akashic 其他会话标题目录；read 按需读取单个会话去噪后的人话骨架",
    )
    hours: int = Field(default=72, ge=0, le=720, description="action=list 回溯小时数（默认 72，0 表示不限）")
    limit: int = Field(default=20, ge=1, le=50, description="action=list 最多返回条数（默认 20）")
    session_id: str = Field(default="", description="action=read 时必填：目标会话 ID")
    max_turns: int = Field(default=12, ge=2, le=40, description="action=read 最多保留的人话轮数（默认 12）")
    max_chars: int = Field(default=3500, ge=400, le=12000, description="action=read 返回人话骨架的最大字符数（默认 3500）")


class WatchSessionsTool:
    """只读按需查阅 Akashic 其他可学习会话的目录与人话骨架。"""

    def __init__(self, runtime: Runtime, explorer: SessionExplorer) -> None:
        self._runtime = runtime
        self._explorer = explorer
        self.idempotent = True

    async def prepare(
        self, arguments: Mapping[str, object], source: CallSource | None = None,
    ) -> Mapping[str, object] | str:
        try:
            parsed = WatchSessionsArgs.model_validate(dict(arguments))
        except ValidationError as error:
            return f"参数错误：{error}"
        if parsed.action == "read" and not parsed.session_id.strip():
            return "参数错误：action=read 时必须提供 session_id"
        return parsed.model_dump()

    async def invoke(self, key: str, arguments: Mapping[str, object]) -> Result:
        parsed = WatchSessionsArgs.model_validate(dict(arguments))
        now = datetime.now(self._runtime.zone)
        try:
            if parsed.action == "list":
                payload = await self._explorer.list_sessions(
                    now,
                    hours=float(parsed.hours),
                    limit=parsed.limit,
                )
            else:
                payload = await self._explorer.read_session(
                    now,
                    session_id=parsed.session_id,
                    max_turns=parsed.max_turns,
                    max_chars=parsed.max_chars,
                )
        except Exception as error:  # noqa: BLE001 - 工具统一把只读异常转错误回执
            return Result("error", (ContentPart("text", f"错误：{error}"),))
        return Result("success", (ContentPart("text", json.dumps(payload, ensure_ascii=False, indent=2)),))

    async def query(self, key: str) -> Result | None:
        return None


async def register_watch_tools(
    ctx: Context,
    runtime: Runtime,
    config: Config,
    *,
    description: str,
    explorer: SessionExplorer | None = None,
) -> ToolRef:
    """声明值班工具组并注册 watch_loop 与 watch_sessions 直接调用入口。"""
    tools = ctx.require(TOOLS)
    await tools.declare_group(ctx, description=description, icon="eye")

    @asynccontextmanager
    async def open_tool(_options: Mapping[str, object]) -> AsyncIterator[WatchLoopTool]:
        yield WatchLoopTool(runtime, config)

    loop_ref = await tools.register(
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

    if explorer is not None:
        @asynccontextmanager
        async def open_sessions(_options: Mapping[str, object]) -> AsyncIterator[WatchSessionsTool]:
            yield WatchSessionsTool(runtime, explorer)

        _ = await tools.register(
            ctx,
            name="watch_sessions",
            description=(
                "按需只读浏览近期 Akashic 其他可学习会话目录与去噪人话骨架："
                "action=list 仅返回轻量标题与项目索引（自动排除主会话、无记忆、非公开、已删除与后台内部会话）；"
                "action=read 按需提取单个会话的首条目标与近期人话结论（剥离系统注入并跳过工具流与中间输出）。"
            ),
            parameters=cast(Mapping[str, object], WatchSessionsArgs.model_json_schema()),
            open=open_sessions,
            idempotent=True,
        )

    return loop_ref

from __future__ import annotations

import asyncio
from inspect import signature
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Any, Literal, cast
from contextlib import AbstractAsyncContextManager, AbstractContextManager

from core.common.diagnostic_log import log_timing
from core.common.file_io import run_file_io
from functools import partial
from uuid import uuid4
from agent.plugin_composition import Context
from plugins.ledger.contract import ArtifactRead
from plugins.ledger.contract import MessageReader, MessageWriters, OwnerState, OwnerTransaction
from plugins.models.contract import ModelRequest
from plugins.models.contract import (
    BoundChatModel,
    ChatModels,
)
from agent.plugin_composition.tasks import Task
from plugins.context.contract import MaterialView, ReductionStatus, SummaryCoverage, hidden_indexes
from plugins.models.contract import ContentTransform, PrepareContent, RenderedContent, rejected_segments
from plugins.ledger.contract import ContentPart, Control, HistoryWindow, Input, Message, MessageSnapshot, Output, ToolResult

from plugins.sources.contract import (
    SourceGuard,
)

from plugins.content.contract import Content
from plugins.context.contract import ContextBuilder, MaterialData, SummaryData
from plugins.models.contract import (
    CallReader, ContentRenderer, ContextModel, ModelChecks, ModelContent,
    ModelProjections, ModelSelection, StreamCallback,
)
from plugins.tools.contract import (
    OrderedToolProgram, ToolCatalog, ToolCleanup, ToolPresentation, ToolView,
)
from plugins.turn_projection.contract import TurnProjection


async def run_reply(
    ctx: Context, task: Task, reader: MessageReader, source: str, *,
    models: ChatModels, content: Content, context: ContextBuilder, tools: ToolCatalog,
    cleanup: ToolCleanup,
    check_admission: SourceGuard,
    selection: ModelSelection, tool_program: OrderedToolProgram,
    model_checks: ModelChecks, model_content: ModelContent, model_projection: ModelProjections,
    writers: MessageWriters, owner_state: OwnerState, artifact_reader: ArtifactRead,
    react: Callable[..., Awaitable[Message]],
    materials: AbstractAsyncContextManager[MaterialView],
    turn_projection: TurnProjection,
    history_start: Callable[[str], Awaitable[HistoryWindow | None]] | None = None,
    render_content: ContentRenderer | None = None,
    prepare_content: PrepareContent | None = None,
    dynamic_content_kinds: frozenset[str] | None = frozenset(),
    read_call: CallReader,
    authorize: Callable[[str, Mapping[str, object]], Awaitable[Mapping[str, object] | str]],
    max_output_tokens: int | None,
    max_steps: int,
    max_retry_wait: float | None = 300.0,
    max_parallel_calls: int = 4,
    tool_view: ToolView | None = None,
    tool_names: Sequence[str] | None = None,
    prompt_hints: Sequence[str] = (),
    fixed_bindings: Mapping[str, str] | None = None,
    preview: Callable[[str], AbstractContextManager[StreamCallback]] | None = None,
    reminders: Sequence[Mapping[str, object]] = (),
    terminal_tools: frozenset[str] = frozenset(),
    presentation: ToolPresentation | None = None,
    history: Literal["session", "own"] = "session",
    before_step: Callable[[], Awaitable[None]] | None = None,
    retry_wake: asyncio.Event | None = None,
) -> Message:
    """普通组合拥有本次程序资源，Source 不必同步签发模型或内容 writer。"""
    mark = partial(log_timing, session_id=reader.session_id, source=source)
    mark("reply.begin")
    if tool_names is not None:
        if tool_view is not None or fixed_bindings is None:
            raise ValueError("旧工具名称只可核对原固定 binding")
        if len(set(tool_names)) != len(tool_names) or set(tool_names) != set(
            fixed_bindings
        ):
            raise ValueError("旧工具名称与原固定 binding 不一致")
    # 1. 内容检查器与模型绑定覆盖整个程序，取消时先排空已开始的工具。
    prompt_hints = tuple(prompt_hints)
    reader = reader.incremental()
    with reader.read_snapshot():
        check_admission()
        source_head = reader.head(source=source)
        through_seq = reader.head()
        saved_selection = reader.metadata()
    def check(transaction: OwnerTransaction | None = None) -> None:
        check_admission(transaction=transaction)

    def read_open(messages: Sequence[Message]) -> tuple[tuple[Message, ...], tuple[str, ...]]:
        """同一短快照内只取未闭合 Turn 正文，历史分段只保留引用。"""
        turns = turn_projection.project(messages, source, include_closed=False)
        if not turns or turns[-1].status != "open":
            return (), ()
        # 开放尾段的成员已经在这份固定视图里，直接复用，不再逐 ID 同步点查。
        index = {message.message_id: message for message in messages}
        members: list[Message] = []
        for identity in turns[-1].message_ids:
            message = index.get(identity)
            if message is None:
                raise RuntimeError("同一快照中的 Turn 消息缺失")
            members.append(message)
        # A new input may summarize earlier failed work; retry still keeps its original inputs.
        latest_input = max((item.seq for item in members if isinstance(item.body, Input)), default=-1)
        failed_before_input = max((item.body.through_seq for item in messages
                                  if item.source == source and isinstance(item.body, Control)
                                  and item.body.action == "failure"
                                  and item.body.through_seq < latest_input), default=-1)
        kept = tuple(item.message_id for item in members
                     if isinstance(item.body, Input) and item.seq > failed_before_input)
        return tuple(members), kept

    # Turn 投影与 react 共用同一份已提交前缀：history_view 持有共享读面直到
    # react 自己的快照接手，历史只解码一次。投影与成员提取是不受调用方约束的
    # 全量扫描，必须留在可排空 worker 内，避免长历史时占住事件循环。
    # 摘要已连续覆盖的前缀不进入请求，只读其后的窗口；own 不带会话摘要，仍读完整历史。
    window: HistoryWindow | None = None
    if history != "own" and history_start is not None:
        covered = await history_start(reader.session_id)
        if covered is not None:
            window = await run_file_io(lambda: _clamp_window(reader, source, covered, through_seq, source_head))

    def read_history() -> tuple[MessageSnapshot, tuple[Message, ...], tuple[str, ...]]:
        view = reader.committed_window(window, through_seq=through_seq)
        return view, *read_open(view)

    history_view, opened, keep_input_ids = await run_file_io(read_history)
    chosen = selection.read(opened)
    if chosen is None:
        chosen = selection.read_saved(saved_selection or {})
    # 新来源尚无自己的序号，清理范围从入口快照之后开始。
    boundary = through_seq if source_head < 0 else source_head
    from_seq = min((message.seq for message in opened), default=boundary + 1)
    del opened
    mark("reply.selection.end", counts={"messages": len(history_view)})
    # 请求只看可见历史：其他来源未完成的轮次不进入请求；own 时只看本来源，不带会话摘要也不压缩整个会话。
    context = RequestHistory(context, source, own=history == "own")
    async with (
        cleanup(reader, source, from_seq, task=task, drain=tools.drain_calls),
        content.bind() as view,
        models.execution(model_id=chosen.model_id, reasoning_effort=chosen.reasoning_effort) as execution,
        materials as material_view,
    ):
        model = execution.chat()
        # 推理与正文共用输出额度；在冻结请求前确定预算，Context 同样预留它。
        if max_output_tokens is None:
            max_output_tokens = model.descriptor.capabilities.max_output_tokens or 32768
        mark("tools.menu.begin")
        # 新来源的首个工具调用也没有前一轮闭合边界。旧版工具菜单不接收窗口。
        menu_options = {}
        if source_head < 0 and window is not None and "window" in signature(tool_program.create_menu).parameters:
            menu_options["window"] = window
        menu = await tool_program.create_menu(
            reader, source, content=view.checks,
            check_start=check,
            authorize=authorize, view=tool_view, limit=model.max_tool_schemas,
            fixed_bindings=fixed_bindings, presentation=presentation,
            child_permit=task.child_permit if task.has_external_permit else None, **menu_options,
        )
        mark("tools.menu.end", counts={"tools": len(menu.names)})
        if terminal_tools - menu.names:
            raise ValueError("终结工具必须属于本次允许目录")
        output = writers.bind(
            ctx, author="assistant", source=source, body_types=(Output,),
            check_metadata=view.check_metadata,
            content={**view.checks, "model.facts": model_checks.check_facts, "model.tool_rejection": model_checks.check_tool_rejection, "context.summary": context.check_summary, "context.notice": context.check_notice}, check_call=menu.check_call,
        )(reader.session_id)
        task.on_close(output.expire)
        # 引擎放弃未完成区段是来源的终止控制，不是模型输出：正文与检查器都归来源侧。
        # 只在仍持有本来源提交权时允许写入，否则新输入已经取代了这一轮。
        controls = writers.bind(
            ctx, author="app", source=source, body_types=(Control,), content={},
        )(reader.session_id)
        task.on_close(controls.expire)

        async def aborted(reason: str) -> Message:
            if not task.active:
                raise asyncio.CancelledError
            check()
            head = reader.head(source=source)
            # 放弃已关闭本段：不取消当前任务——这一轮是正常收尾，返回消息让来源自己让位。
            return await controls.append_async(
                uuid4().hex, Control("abandon", head, reason),
                expected_source_head=head,
            )

        artifacts: Mapping[str, tuple[Mapping[str, Any], ...]] = {}
        image_refs: dict[str, str] = {}

        def render(part: ContentPart):
            return model_content.render(part, artifacts=artifacts, read_message=reader.get)

        renderer = render if render_content is None else render_content

        def prepare(messages: tuple[Message, ...], source: str, tools: frozenset[str],
                    seen: frozenset[tuple[str, int]]) -> ContentTransform:
            transform = prepare_content(messages, source, tools, seen, reader.get) if prepare_content is not None else None
            if not image_refs and transform is not None:
                return transform
            return _with_image_handles(transform, renderer, image_refs)

        # 未声明动态范围的贡献者仍要逐轮重算。基础投影本身也始终重查 artifact_ref。
        kinds = dynamic_content_kinds
        if prepare_content is None:
            kinds = frozenset({"artifact_ref"})
        elif kinds:
            kinds = kinds | {"artifact_ref"}
        projection = model_projection.create(
            model, source=source, render_content=renderer,
            tool_name=menu.name, read_call=read_call, check_summary=context.check_summary, keep_input_ids=keep_input_ids,
            dynamic_content_kinds=kinds, prepare_content=prepare,
            tool_names=menu.names if prepare_content is not None else frozenset(),
        )

        # 2. 内容协议提示与解码来自同一 view；Context 仍只接收已取得的材料。
        async def build_materials(messages: tuple[Message, ...]) -> MaterialData:
            nonlocal artifacts, image_refs
            mark("materials.begin")
            if history == "own":
                messages = own_messages(messages, source)
            result = await material_view.prepare(
                messages, source, caller=ctx, reminders=tuple(reminders),
            )
            image_refs = {
                handle: target
                for ref in cast(Sequence[Mapping[str, object]], result.get("references", ()))
                if isinstance(handle := ref.get("ref"), str) and handle.startswith("img-")
                and isinstance(target := ref.get("resolved_ref"), str)
            }
            if history == "own":
                result = {key: value for key, value in result.items() if key != "summary"}
            if render_content is None:
                coverage = _coverage(result)
                covered = set() if coverage is None else {message.message_id for message in messages if coverage.covers(message)}
                visible = visible_messages(messages, source, coverage)
                identities = _attachment_candidates(visible, covered, keep_input_ids)
                raw_refs = await run_file_io(lambda: reader.attachments_for(identities)) if identities else ()
                id_set = frozenset(identities)
                visible_msgs = tuple(m for m in messages if m.message_id in id_set)
                refs = model_content.filter_replay_attachments(visible_msgs, raw_refs) if raw_refs else ()
                if not refs:
                    artifacts = {}
                else:
                    current = await run_file_io(lambda: reader.attachments_for(keep_input_ids))
                    artifacts = await model_content.load_artifacts(
                        artifact_reader, refs,
                        accepts_images="image" in model.descriptor.capabilities.input_modalities,
                        accepts_audio="audio" in model.descriptor.capabilities.input_modalities,
                        current_artifact_ids=frozenset(ref.artifact_id for ref in current),
                    )
            check()
            mark("materials.end")
            return {**result, "system_prompt": "\n\n".join(
                part for part in (cast(str, result["system_prompt"]), *view.prompts, *prompt_hints, menu.system_prompt) if part
            )}

        async def reduce(
            snapshot: tuple[Message, ...], prepared: MaterialData, request: ModelRequest,
            model: BoundChatModel, projection: ContextModel, *, source: str, force: bool,
            required: bool = True,
            on_status: ReductionStatus | None = None, summary_limit: int | None = None,
            history_after: int = -1,
        ) -> SummaryData | None:
            # 未完成的其他来源仍不进入摘要；覆盖按真实消息身份记录，不再阻挡后续已结算批次。
            hidden = hidden_indexes(snapshot, source, _coverage(prepared))
            if summary_limit is not None:
                summary_limit -= sum(index < summary_limit for index in hidden)
            snapshot = tuple(message for index, message in enumerate(snapshot) if index not in hidden)
            result = await material_view.reduce(snapshot, prepared, request, model, projection,
                                                source=source, force=force, required=required, on_status=on_status,
                                                summary_limit=summary_limit, history_after=history_after)
            check()
            return result

        try:
            # 旧版 v2 服务也接收 **kwargs，但转交的引擎不认识首步快照。
            options = {"initial_snapshot": history_view} if "initial_snapshot" in signature(react).parameters else {}
            return await react(
                reader, output, model=model, context=context, projection=projection,
                materials=build_materials, content=view, tools=menu,
                max_output_tokens=max_output_tokens, max_steps=max_steps, max_retry_wait=max_retry_wait,
                reduce=None if history == "own" else reduce, preview=preview, terminal_tools=terminal_tools,
                max_parallel_calls=max_parallel_calls,
                state=owner_state.open_scoped(ctx, "generation"),
                check_start=check,
                before_step=before_step,
                retry_wake=retry_wake,
                aborted=aborted,
                window=window, **options,
            )
        finally:
            output.expire()
            controls.expire()


def _attachment_candidates(
    messages: Sequence[Message], covered: set[str], keep_input_ids: tuple[str, ...],
) -> tuple[str, ...]:
    """没有可见附件时省去账本读取，否则保留原有的候选顺序和引用预算。"""
    rejected = rejected_segments(messages)
    identities: list[str] = []
    has_artifact = False
    for message in messages:
        identity, body = message.message_id, message.body
        if identity in covered and identity not in keep_input_ids:
            continue
        if identity in rejected or isinstance(body, ToolResult) and body.call_ref.message_id in rejected:
            continue
        identities.append(identity)
        if not has_artifact and not isinstance(body, Control):
            has_artifact = any(isinstance(part, ContentPart) and part.kind == "artifact_ref" for part in body.parts)
    return tuple(identities) if has_artifact else ()


# 摘要覆盖的前缀之外，窗口还要容下本来源进行中的一轮和最近一条输入（恢复、reminder 与召回都从这里读）。
# 窗口内本来源的 abandon 可能放弃窗口前仍缺回执的调用，结算要看完整历史，这时不用窗口。
def _clamp_window(
    reader: MessageReader, source: str, covered: HistoryWindow, through_seq: int, source_head: int,
) -> HistoryWindow | None:
    # 两个 head 来自同一入口快照。新来源没有需要恢复的本轮记录，保留至少一条消息供材料定位会话。
    if source_head < 0:
        after = min(covered.after_seq, through_seq - 1)
        return HistoryWindow(after, covered.revision) if after >= 0 else None
    finished = reader.latest_finished_output_seq(source, after_seq=-1, through_seq=through_seq)
    latest_input = reader.latest_input_seq(source, through_seq=through_seq)
    after = min(covered.after_seq, -1 if finished is None else finished,
                through_seq if latest_input is None else latest_input - 1)
    if after < 0:
        return None
    abandoned = reader.scan_controls(
        lambda rows: any(control.action == "abandon" for _, control in rows),
        source=source, after_seq=after, through_seq=through_seq,
    )
    return None if abandoned else HistoryWindow(after, covered.revision)


def _with_image_handles(
    transform: ContentTransform | None, render: ContentRenderer, references: Mapping[str, str],
) -> ContentTransform:
    """只标注本次材料授权的精确引用。重复读同一图时，各结果保留各自的句柄。"""
    def annotate(message: Message, index: int) -> RenderedContent | None:
        value = transform(message, index) if transform is not None else None
        if value is not None or not references or not isinstance(message.body, ToolResult):
            return value
        part = message.body.parts[index]
        if part.kind != "artifact_ref":
            return None
        handle = f"img-{message.seq}-{index}"
        if references.get(handle) != part.value:
            return None
        return RenderedContent(({"type": "text", "text": f"内联图片句柄 {handle}"}, *render(part)))

    return annotate


def own_messages(messages: Sequence[Message], source: str) -> tuple[Message, ...]:
    return tuple(message for message in messages if message.source == source)


def _coverage(materials: MaterialData) -> SummaryCoverage | None:
    summary = cast(SummaryData | None, materials.get("summary"))
    return None if summary is None else SummaryCoverage.decode(summary["coverage"])


def visible_messages(messages: Sequence[Message], source: str, coverage: SummaryCoverage | None = None) -> Sequence[Message]:
    hidden = hidden_indexes(messages, source, coverage)
    if not hidden:
        return messages
    return tuple(message for index, message in enumerate(messages) if index not in hidden)


class RequestHistory:
    """只改变交给请求组装的历史；读面、提交、竞争检查与恢复仍使用整个会话的真实日志。"""

    def __init__(self, context: ContextBuilder, source: str, *, own: bool):
        self._context = context
        self._source = source
        self._own = own
        self.check_summary = context.check_summary
        self.check_notice = context.check_notice
        self.settled_prefixes = context.settled_prefixes
        self.reminder_content = context.reminder_content

    def _view(self, snapshot: Sequence[Message], materials: MaterialData) -> Sequence[Message]:
        if self._own:
            return own_messages(snapshot, self._source)
        return visible_messages(snapshot, self._source, _coverage(materials))

    # 窗口起点取自快照本身：账本在窗口失效时改给完整历史，组装随之按完整历史理解。
    def build(self, snapshot: Sequence[Message], **options: Any) -> ModelRequest:
        return self._context.build(self._view(snapshot, options["materials"]), history_after=_after(snapshot), **options)

    def build_attempt(self, snapshot: Sequence[Message], **options: Any) -> tuple[ModelRequest, str | None]:
        return self._context.build_attempt(self._view(snapshot, options["materials"]), history_after=_after(snapshot), **options)


def _after(snapshot: Sequence[Message]) -> int:
    return snapshot.after_seq if isinstance(snapshot, MessageSnapshot) else -1

"""只摘要已结算的完整消息前缀；原始事实和 provider 调用账保持各自的 owner。"""
from __future__ import annotations

import json
import logging
import re
from bisect import bisect_right
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, replace
from uuid import uuid4

from plugins.ledger.contract import (
    CallRef,
    ContentPart,
    Control,
    Input,
    Message,
    Output,
    Part,
    ToolCall,
    ToolResult,
    body_to_dict,
    json_value,
    origin,
)
from plugins.models.contract import (
    BoundChatModel,
    ContextLengthError,
    ModelError,
    ModelRequest,
    ModelTimeoutError,
    RateLimitError,
    REJECTED_CALL_NOTICE,
    REJECTED_INPUT_NOTICE,
    REJECTED_KEEP_KINDS,
    REJECTED_OUTPUT_NOTICE,
    StreamCallback,
    TransportError,
    rejected_result_notice,
    rejected_segments,
)
from plugins.turn_projection.contract import TurnProjection

logger = logging.getLogger(__name__)

ToolNameResolver = Callable[[str], str]

HEADINGS = (
    "## Goal",
    "## Constraints & Preferences",
    "## Key Decisions",
    "## Progress",
    "### Done",
    "### In Progress",
    "### Blocked",
    "## Next Steps",
    "## Relevant Files",
    "## Critical Context",
)
_TOP_LEVEL_HEADINGS = frozenset(h for h in HEADINGS if h.startswith("## "))
_HIDDEN_PART_KINDS = frozenset({
    "model.facts",
    "context.summary",
    "context.notice",
    "compaction.boundary",
    "model.selection",
    "tool.selection",
})

SUMMARY_SYSTEM_PROMPT = (
    "你是一个严谨的上下文压缩摘要器，负责把对话历史整理为供后续 Agent 无缝接续工作的结构化检查点。"
    "你只做事实提炼与状态整合，绝不续写对话、不调用工具、不评论输入日志格式，也不要提及压缩或摘要过程。"
)

SUMMARY_TEMPLATE = """必须严格使用以下 Markdown 标题结构（不适用可省略或填 `(none)`，不要输出 `<template>` 标签）：
<template>
## Goal
- [一两句简明概括用户当前要完成的核心目标]

## Constraints & Preferences
- [用户明确表达的要求、约束、偏好和范围边界；只以 [User] 原话为依据，不得把 [Automation] 或助手猜测升级为用户事实；无则写 `(none)`]

## Key Decisions
- [已做出的关键技术/方案决策及核心原因；无则写 `(none)`]

## Progress
### Done
- [已完成的目标或里程碑（合并琐碎探索过程）；无则写 `(none)`]
### In Progress
- [当前正在推进的工作；仍在运行的后台执行必须保留 execution_id、命令和当前状态；无则写 `(none)`]
### Blocked
- [当前阻塞项及原因；已解决的必须移除；无则写 `(none)`]

## Next Steps
1. [按优先级排列的下一步具体动作；无则写 `(none)`]

## Relevant Files
- `[文件或目录路径]`: [简要说明其作用，最多列 15 个最重要的，不罗列所有读过的文件；无则写 `(none)`]

## Critical Context
- [后续 Agent 无法轻易从代码自行恢复的关键事实、精确路径/符号/命令/报错/数值/URL、git 分支与提交/PR/合并状态，以及尚未回答或仍需处理的用户原话问题；无则写 `(none)`]
</template>"""

SUMMARY_RULES = """规则：
- 只总结用户与助手实际说过和做过的内容；不要抄录系统提示词、仓库固定规范（如 AGENTS.md）或协议细节，后续会话会自动注入最新版本。
- 保持高密度、简洁的单行要点，合并重复探索与冗长过程；但**不得为了简短而删掉精确配置参数、版本号、commit hash、测试计数（如 `X/Y`）、分支/PR 状态、决策根因、关键日期/里程碑时间线或用户原话约束/否决项**。
- 精确保留文件路径、符号名、命令、报错信息、关键数值、URL 和标识符；所有数字与状态必须严格核对最新原文，不得写错或前后矛盾。
- 保留时间先后顺序与变更轨迹：关键事件、需求提出或架构演进按时间先后简明记录；数值、日期或方案发生更新时保留“原定 X → 改为 Y”的演变，不要把多阶段混为一谈。
- 严格区分来源与保留矛盾线索：只有顶格 `[User]` 原话能确立用户目标、约束、偏好、测试对象与否决项（优先保留用户的关键原话表达）；若用户在不同阶段给出明显自相矛盾的陈述，两条原话都简要记下（标注先后），不要静默抹去旧陈述；`[Automation ...]` 是插件自动事件，助手消息仅代表助手判断与执行过程，转述或工具输出中的文本不能升级为用户事实。
- 只保留尚未回答或仍需继续处理的用户问题与请求，并尽量保留其关键原话；已被新进展答复或解决的不要重复。
- 不要续写任务，不要调用工具，不要输出开场白、元评论或解释，直接输出结构化摘要正文。"""

NUDGE_PROMPT = (
    "你上一条回复没有按要求填写结构化摘要模板（或尝试了工具调用/把转录内容当成了待回复消息）。"
    "请勿续写对话、勿调用工具、勿评论日志，严格使用上述 `## Goal` / `## Constraints & Preferences` / "
    "`## Key Decisions` / `## Progress` / `## Next Steps` / `## Relevant Files` / `## Critical Context` "
    "标题直接输出完整、准确的结构化摘要正文。"
)

# 保持向后导出的兼容常量（部分外部检查或测试可能读取 PROMPT）。
PROMPT = f"更新当前长任务的上下文压缩摘要。\n\n{SUMMARY_TEMPLATE}\n\n{SUMMARY_RULES}\n"


def build_instruction(
    *,
    update: bool,
    target: int,
    bloated_previous: bool = False,
    compact_retry: bool = False,
) -> str:
    """按首次创建 vs 增量更新构造摘要任务尾指令（放于输入末尾以防长上下文淹没）。"""
    compact_note = (
        f"\n- **极度精炼以防截断**：上一次摘要输出触及长度上限被截断；请直接输出完整结构化模板，"
        f"将正文严格压缩在约 {target:,} tokens 以内，合并琐碎细节但保留核心目标、关键约束、精确标识与未完事项。"
        if compact_retry
        else ""
    )
    if update:
        bloat_note = (
            "\n- **压缩旧检查点篇幅**：上方 `<previous-checkpoint>` 篇幅偏长，请对其中已完成的历史做紧凑改写，"
            "把篇幅优先留给本段 `<conversation-transcript>` 中的最新状态变更、精确标识、用户约束、关键决策与活跃未完事项，"
            "绝不要因为搬运旧流水账而省略最新进展或导致输出被截断。"
            if bloated_previous
            else ""
        )
        header = (
            f"请将上方的 `<previous-checkpoint>` 与 `<conversation-transcript>` 合并更新为一份约 {target:,} tokens 以内的最新结构化检查点。\n\n"
            "增量更新原则：\n"
            "- 较新的对话记录始终优先于旧检查点。\n"
            "- 默认保留旧检查点中的有效信息（核心目标、用户约束、关键决策、未完成事项与重要背景），"
            "除非较新对话明确推翻、替代、解决了它们或使其不再相关。\n"
            "- 必须同步收敛状态：已在较新对话中完成、解决、取消或改道的事项，必须从 `### In Progress`、`### Blocked`、`## Next Steps` "
            "移入 `### Done` 或移除，不得把已结束的阻塞、旧方案或已答复问题留在活跃章节。\n"
            f"- 合并已完成历史，不逐条抄录旧检查点流水账，控制篇幅在目标预算内。{bloat_note}{compact_note}"
        )
    else:
        header = (
            f"请将上方的 `<conversation-transcript>` 总结为一份约 {target:,} tokens 以内的结构化检查点，"
            f"供下一个 Agent 直接接续当前工作。{compact_note}"
        )
    return "\n\n".join((header, SUMMARY_TEMPLATE, SUMMARY_RULES))


class SummaryError(ValueError):
    """摘要不能满足完整前缀、容量或输出合同。"""


class SummaryCapacityError(SummaryError):
    """摘要模型调用正常，但压缩已结算历史救不了当前请求；文案自带用户出口。"""


# OpenCode 式 5 级渐进降采样：整条保留 -> 裁工具输出 -> 省工具输出+裁参数 -> 仅留用户输入 -> 省略整组。
_LEVEL_FULL = 0
_LEVEL_OUTPUTS_CLIPPED = 1
_LEVEL_OUTPUTS_REMOVED = 2
_LEVEL_USER_ONLY = 3
_LEVEL_OMITTED = 4
_TRANSCRIPT_LEVELS = (_LEVEL_FULL, _LEVEL_OUTPUTS_CLIPPED, _LEVEL_OUTPUTS_REMOVED, _LEVEL_USER_ONLY, _LEVEL_OMITTED)
# 常规 FULL 级对单条超大工具输出与超长工具参数设噪声上限，保护用户原话与助手文本的注意力信号密度。
FULL_TOOL_RESULT_CHARS = 3_000
FULL_TOOL_CALL_CHARS = 3_000
# 降采样级（OUTPUTS_CLIPPED / OUTPUTS_REMOVED / USER_ONLY）保留的总字符数（头尾各半）。
TRANSCRIPT_CLIP_CHARS = 1_500
# 兼容常量（保留给依赖或文档参考）。
EXCERPT_CHARS = (4000, 1000, 200)
# 本地估算放得下而 provider 仍拒绝时的逐步收缩比例（与 OpenCode SHRINK_STEPS 一致，锚定首次拒绝基线）。
SHRINK_STEPS = (0.85, 0.70, 0.50, 0.35)
MAX_SUMMARY_TRIMS = len(SHRINK_STEPS)
# 摘要挡在回合前，上游要求的单次等待超过它就结束本次摘要，不把回合挂在退避上。
SUMMARY_MAX_RETRY_WAIT = 300.0
# 阻断回合的摘要：每个模型的裁剪、纠偏和重试共用这份物理尝试额度，一次压缩还共用下面的总期限。
SUMMARY_MAX_ATTEMPTS = 11
SUMMARY_DEADLINE_SECONDS = 900.0

_META_REFUSAL_MARKERS = (
    "原始会话转录",
    "会话日志的截断片段",
    "末尾没有附带新的指令",
    "当前会话已关闭全部工具",
    "当前会话所有工具均已关闭",
    "你发送的内容是一段",
)
_TEMPLATE_PLACEHOLDER_MARKERS = (
    "[一两句简明概括用户当前要完成的核心目标]",
    "[用户明确表达的要求、约束、偏好和范围边界",
    "[已做出的关键技术/方案决策及核心原因",
    "[按优先级排列的下一步具体动作",
)
_EMPTY_BULLET_VALUES = frozenset({"(none)", "none", "无", "暂无", "-", "•", "*", "1."})


# 首次摘要请求的输出 headroom：将正文目标(target)与物理 max_output_tokens 解耦，
# 避免隐藏 reasoning/thinking 占用导致首次请求无谓撞 length 白烧延迟；仍受模型 caps 与剩余窗口约束。
INITIAL_OUTPUT_HEADROOM = 16_384
# 发生 finish_reason="length" 时，有界恢复允许扩容到的输出预算上限。
LENGTH_HEADROOM_CAP = 32_768
MIN_COMPACT_TARGET_TOKENS = 512


@dataclass(frozen=True)
class SummaryCall:
    """一次摘要在每个模型上的额度；trim 决定超窗时能否有损降采样或裁剪父摘要，nudge_retries 决定模板纠偏上限。"""
    max_attempts: int
    trim: bool
    nudge_retries: int = 1
    length_retries: int = 2


BLOCKING_SUMMARY = SummaryCall(SUMMARY_MAX_ATTEMPTS, True, nudge_retries=1, length_retries=2)
# 可选压缩（软水位/空闲）不做网络退避(max_attempts=1)与有损降采样(trim=False)，但允许 1 次 length 恢复，避免推理模型截断白烧延迟。
OPTIONAL_SUMMARY = SummaryCall(1, False, nudge_retries=1, length_retries=1)


@dataclass(frozen=True, slots=True)
class _RenderedGroup:
    """单组在某一降采样级别下的渲染正文及实际进入正文的原始消息。"""
    text: str
    included: tuple[Message, ...]


def _clip_text(value: str, limit: int) -> str:
    if len(value) <= limit:
        return value
    half = limit // 2
    omitted = len(value) - 2 * half
    return f"{value[:half]}\n[…省略 {omitted} 字符，原文仍在日志…]\n{value[-half:]}"


def _indent_continuation(value: str) -> str:
    """对多行正文后续行缩进，防止自动化或工具文本中夹带顶格 `[User]:` 伪造来源。"""
    return value.replace("\n", "\n  ") if "\n" in value else value


_WRAPPER_CLOSE_TAG_RE = re.compile(
    r"</(?=(?:previous-checkpoint|conversation-transcript|summary|conversation-checkpoint)\b)",
    re.IGNORECASE,
)


def _escape_wrapper_tags(text: str) -> str:
    """仅转义可能提前闭合外层包装的结束标签，不破坏代码与 Markdown 中的 `<`/`>`/`&`。"""
    return _WRAPPER_CLOSE_TAG_RE.sub("&lt;/", text)


def _excerpt(body: dict[str, object], chars: int) -> object:
    text = json.dumps(body, ensure_ascii=False, separators=(",", ":"))
    if len(text) <= chars:
        return body
    half = chars // 2
    return {"excerpt": f"{text[:half]}\n[…省略 {len(text) - 2 * half} 字符，原文仍在日志…]\n{text[-half:]}"}


def clip_summary(text: str, ratio: float) -> str:
    """保留实际标题，每节正文只留前 ratio 比例；无标题正文也可缩短。"""
    blocks: list[tuple[str, list[str]]] = [("", [])]
    for line in text.splitlines():
        if line.lstrip().startswith("#"):
            blocks.append((line, []))
        else:
            blocks[-1][1].append(line)
    sections: list[str] = []
    for heading, body in blocks:
        content = "\n".join(body).strip()
        keep = content[:int(len(content) * ratio)].rstrip()
        sections.append("\n".join(part for part in (heading, keep) if part)
                        + ("…（篇幅所限已截断）" if keep != content else ""))
    return "\n".join(section for section in sections if section)


def recoverable(error: BaseException) -> bool:
    """摘要层可以降级处理的失败：格式/容量不合，或 provider 的可恢复错误。"""
    return isinstance(error, SummaryError) or ModelError.matches(
        error, ContextLengthError, ModelTimeoutError, RateLimitError, TransportError)


def source_text(messages: Sequence[Message], *, excerpt: int | None = None) -> str:
    """把精确原文作为低信任 JSON 资料（供 Markdown 记忆等消费者读取）；不把模型私有 replay 当成待学习正文。"""
    rows: list[dict[str, object]] = []
    for message in messages:
        body = message.body
        if not isinstance(body, Control):
            body = replace(body, parts=tuple(
                part for part in body.parts
                if not isinstance(part, ContentPart) or part.kind not in _HIDDEN_PART_KINDS
            ))
        data = body_to_dict(body)
        rows.append({"message_id": message.message_id, "source": message.source, "author": message.author,
                     "actor": origin(message).actor.value, "seq": message.seq,
                     "body": data if excerpt is None else _excerpt(data, excerpt)})
    return json.dumps(rows, ensure_ascii=False, separators=(",", ":"))


def _render_part_value(part: ContentPart) -> str:
    if part.kind == "text" and isinstance(part.value, str):
        return part.value
    if part.kind in {"attachment", "media", "image", "audio", "file"}:
        val = json_value(part.value)
        if isinstance(val, dict):
            name = val.get("filename") or val.get("name") or val.get("artifact_id") or ""
            mime = val.get("media_type") or val.get("mime") or part.kind
            return f"[Attached {mime}{f': {name}' if name else ''}]"
        return f"[Attached {part.kind}]"
    if part.kind == "model.tool_rejection":
        val = json_value(part.value)
        if isinstance(val, dict):
            return f"[Tool call rejected: {val.get('name', '?')} — {val.get('error', '')}]"
    if isinstance(part.value, str):
        return part.value
    return json.dumps(json_value(part.value), ensure_ascii=False, separators=(",", ":"))


def _resolve_tool(binding_id: str, tool_name: ToolNameResolver | None) -> str:
    if tool_name is None:
        return binding_id[:12]
    try:
        resolved = tool_name(binding_id)
        return resolved if resolved else binding_id[:12]
    except Exception:
        return binding_id[:12]


def format_message(
    message: Message,
    level: int = _LEVEL_FULL,
    *,
    tool_name: ToolNameResolver | None = None,
    clip_chars: int = TRANSCRIPT_CLIP_CHARS,
) -> str:
    """将单条 Ledger Message 渲染为高信息密度的可读对话转录行，按 level 渐进降采样。"""
    if level >= _LEVEL_OMITTED:
        return ""
    body = message.body
    if isinstance(body, Control):
        if body.action in {"abandon", "failure"}:
            detail = f": {_indent_continuation(_clip_text(body.reason, clip_chars))}" if body.reason else ""
            return f"[Control {body.action} through seq={body.through_seq}{detail}]"
        return ""
    if isinstance(body, Input):
        actor = origin(message).actor.value
        label = "[User]" if actor == "user" else f"[Automation source={message.source}]"
        chunks = [
            _render_part_value(part)
            for part in body.parts
            if isinstance(part, ContentPart) and part.kind not in _HIDDEN_PART_KINDS
        ]
        text = "\n".join(c for c in chunks if c)
        if not text:
            return ""
        if level >= _LEVEL_USER_ONLY:
            text = _clip_text(text, clip_chars)
        return f"{label}: {_indent_continuation(text)}"
    if level >= _LEVEL_USER_ONLY:
        return ""
    if isinstance(body, Output):
        lines: list[str] = []
        for part in body.parts:
            if isinstance(part, ToolCall):
                args = json.dumps(json_value(part.arguments), ensure_ascii=False, separators=(",", ":"))
                args_limit = clip_chars if level >= _LEVEL_OUTPUTS_REMOVED else max(clip_chars, FULL_TOOL_CALL_CHARS)
                args = _clip_text(args, args_limit)
                lines.append(f"[Assistant tool call]: {_resolve_tool(part.binding_id, tool_name)}({_indent_continuation(args)})")
            elif isinstance(part, ContentPart) and part.kind not in _HIDDEN_PART_KINDS:
                rendered = _render_part_value(part)
                if rendered:
                    lines.append(f"[Assistant]: {_indent_continuation(rendered)}")
        return "\n".join(lines)
    if isinstance(body, ToolResult):
        label = "[Tool result]" if body.outcome == "success" else f"[Tool error ({body.outcome})]"
        if level >= _LEVEL_OUTPUTS_REMOVED:
            return f"{label}: [omitted]"
        chunks = [
            _render_part_value(part)
            for part in body.parts
            if isinstance(part, ContentPart) and part.kind not in _HIDDEN_PART_KINDS
        ]
        text = "\n".join(c for c in chunks if c)
        if not text:
            return f"{label}: (empty)"
        res_limit = clip_chars if level >= _LEVEL_OUTPUTS_CLIPPED else max(clip_chars, FULL_TOOL_RESULT_CHARS)
        text = _clip_text(text, res_limit)
        return f"{label}: {_indent_continuation(text)}"
    return ""


def has_renderable_content(
    groups: Sequence[tuple[Message, ...]],
    *,
    tool_name: ToolNameResolver | None = None,
) -> bool:
    """判断待摘要批次中是否至少包含一条可渲染文本消息（用于跳过纯 compaction.boundary 等无增量批次）。"""
    return any(
        bool(format_message(msg, _LEVEL_FULL, tool_name=tool_name))
        for group in groups
        for msg in group
    )


def _render_group(
    group: tuple[Message, ...],
    level: int,
    *,
    tool_name: ToolNameResolver | None,
) -> _RenderedGroup:
    if level >= _LEVEL_OMITTED:
        return _RenderedGroup("", ())
    parts: list[str] = []
    included: list[Message] = []
    for msg in group:
        line = format_message(msg, level, tool_name=tool_name)
        if line:
            parts.append(line)
            included.append(msg)
    return _RenderedGroup("\n".join(parts), tuple(included))


def _protected_cuts(messages: tuple[Message, ...], projection: TurnProjection,
                    *, keep_open: bool) -> set[int]:
    """合并各来源的完整 Turn 区间，交错成员之间不能切开。"""
    positions = {message.message_id: index for index, message in enumerate(messages)}
    protected: set[int] = set()
    for source in sorted({message.source for message in messages}):
        for turn in projection.project(messages, source):
            if turn.status == "open" and not keep_open:
                continue
            ids = (*turn.message_ids, *(identity for _, identity in turn.observations))
            if turn.ending_message_id is not None:
                ids += (turn.ending_message_id,)
            if ids:
                indexes = [positions[identity] for identity in ids]
                protected.update(range(min(indexes) + 1, max(indexes) + 1))
    return protected


def window_starts(
    messages: tuple[Message, ...], projection: TurnProjection, *,
    settled_prefixes: Callable[[tuple[Message, ...]], tuple[int, ...]],
) -> tuple[int, ...]:
    """首次窗口只能从完整单元开始，当前未结束工作也作为整体保留。"""
    protected = _protected_cuts(messages, projection, keep_open=True)
    return tuple(index for index in (0, *settled_prefixes(messages))
                 if index < len(messages) and index not in protected)


def closed_groups(
    messages: tuple[Message, ...], projection: TurnProjection, *,
    settled_prefixes: Callable[[tuple[Message, ...]], tuple[int, ...]],
    after: int = 0,
) -> tuple[tuple[Message, ...], ...]:
    """已结算批次或失败输入可供摘要；失败不改变持久 Turn 与学习资格。"""
    groups: list[tuple[Message, ...]] = []
    ends = set(settled_prefixes(messages))
    seqs = tuple(message.seq for message in messages)
    start = after
    for index in range(after, len(messages)):
        message = messages[index]
        body = message.body
        closed = (isinstance(body, Output) and body.finish != "continue"
                  or isinstance(body, ToolResult)
                  or isinstance(body, Control) and body.action in {"abandon", "failure"})
        if closed and index + 1 in ends:
            # A late failure only releases the prefix it actually observed.
            end = (bisect_right(seqs, body.through_seq, lo=start, hi=index + 1)
                   if isinstance(body, Control) and body.action == "failure" else index + 1)
            if end > start and end in ends:
                groups.append(tuple(messages[start:end]))
                start = end
    return tuple(groups)


# Summaries must not carry what the abandon took out of the model view; outcomes stay as facts.
def _without_rejected(message: Message, hidden: frozenset[str]) -> Message:
    body = message.body
    if isinstance(body, ToolResult) and body.call_ref.message_id in hidden:
        notice = ContentPart("text", rejected_result_notice(body.outcome))
        return replace(message, body=replace(body, parts=(notice,)))
    if message.message_id not in hidden:
        return message
    if isinstance(body, Input):
        return replace(message, body=Input((ContentPart("text", REJECTED_INPUT_NOTICE),)))
    assert isinstance(body, Output)
    parts: list[Part] = []
    for part in body.parts:
        if isinstance(part, ToolCall):
            parts.append(replace(part, arguments={}))
        elif part.kind == "model.tool_rejection":
            parts.append(ContentPart("text", REJECTED_CALL_NOTICE))
        elif part.kind in REJECTED_KEEP_KINDS:
            parts.append(part)
        elif not any(isinstance(item, ContentPart) and item.value == REJECTED_OUTPUT_NOTICE for item in parts):
            parts.append(ContentPart("text", REJECTED_OUTPUT_NOTICE))
    return replace(message, body=replace(body, parts=tuple(parts)))


def summary_groups(groups: tuple[tuple[Message, ...], ...],
                   snapshot: tuple[Message, ...]) -> tuple[tuple[Message, ...], ...]:
    """摘要不重新引入已放弃调用的迟到正文；调用归属从读面确定。"""
    pending: dict[CallRef, Message] = {}
    abandoned: set[CallRef] = set()
    excluded: set[str] = set()
    outputs: set[str] = set()
    for message in snapshot:
        body = message.body
        if isinstance(body, Output):
            outputs.add(message.message_id)
            pending.update((CallRef(message.message_id, index), message)
                           for index, part in enumerate(body.parts) if isinstance(part, ToolCall))
        elif isinstance(body, ToolResult):
            if body.call_ref in abandoned or body.call_ref.message_id not in outputs:
                excluded.add(message.message_id)
            _ = pending.pop(body.call_ref, None)
        elif isinstance(body, Control) and body.action == "abandon":
            abandoned.update(ref for ref, call in pending.items()
                             if call.source == message.source and call.seq <= body.through_seq)
            pending = {ref: call for ref, call in pending.items() if ref not in abandoned}
    hidden = rejected_segments(snapshot)
    selected = tuple(tuple(_without_rejected(message, hidden) for message in group if message.message_id not in excluded)
                     for group in groups)
    return tuple(group for group in selected if group)


def _substantive_body_line(line: str) -> bool:
    """判断一行正文是否携带真实语义（排除纯占位符、空列表标记和 `(none)`）。"""
    stripped = line.strip()
    if not stripped or stripped.startswith("#"):
        return False
    if any(marker in stripped for marker in _TEMPLATE_PLACEHOLDER_MARKERS):
        return False
    cleaned = stripped.lstrip("-*•0123456789. ").strip("` ").lower()
    return bool(cleaned) and cleaned not in _EMPTY_BULLET_VALUES


def _matches_template(text: str) -> bool:
    """核验摘要正文包含去重后的规范结构标题与真实非空内容，拦截元拒答、模板复述与空壳。"""
    stripped = text.strip()
    if not stripped:
        return False
    lines = [line.strip() for line in stripped.splitlines() if line.strip()]
    if not lines:
        return False
    # 仅在首行不是合法 Markdown 标题时检查元拒答前缀，避免误杀正文提及“原始会话转录”的合法摘要。
    if not lines[0].startswith("#"):
        head = stripped[:350]
        if any(marker in head for marker in _META_REFUSAL_MARKERS):
            return False
    if any(marker in stripped for marker in _TEMPLATE_PLACEHOLDER_MARKERS):
        return False
    distinct_h2 = {line for line in lines if line in _TOP_LEVEL_HEADINGS}
    if len(distinct_h2) < 2 and "## Goal" not in distinct_h2:
        return False
    return any(_substantive_body_line(line) for line in lines)


def _is_bloated_previous(model: BoundChatModel, summary: str, target: int) -> bool:
    if not summary.strip():
        return False
    est = model.estimate_context_tokens(({"role": "user", "content": summary},))
    return est > target


def _summary_target(limit: int, window: int, max_output_tokens: int | None) -> int:
    maximum = min(limit, max_output_tokens or limit)
    return max(1, min(maximum // 2, window // 4))


def _initial_output_limit(limit: int, max_output_tokens: int | None) -> int:
    """首次请求的输出上限：保持 target 紧凑，但给推理模型留足 thinking + 正文 headroom。"""
    desired = max(limit, INITIAL_OUTPUT_HEADROOM)
    return min(desired, max_output_tokens or desired)


def _build_request(
    model: BoundChatModel,
    summary: str,
    transcript: str,
    limit: int,
    *,
    budget_cap: int | None = None,
    target_override: int | None = None,
    output_limit_override: int | None = None,
    compact_retry: bool = False,
) -> ModelRequest:
    """构造摘要请求：system 锚定身份，user 内将历史资料放前、明确指令与模板放末尾（recency 位置）。"""
    caps = model.descriptor.capabilities
    window = caps.context_window
    if window is None:
        raise SummaryError("摘要模型缺少已确认的 context_window")
    target = target_override if target_override is not None else _summary_target(limit, window, caps.max_output_tokens)
    generation_cap = (
        output_limit_override
        if output_limit_override is not None
        else _initial_output_limit(limit, caps.max_output_tokens)
    )
    maximum = min(generation_cap, caps.max_output_tokens or generation_cap)
    bloated = _is_bloated_previous(model, summary, target)
    instruction = build_instruction(
        update=bool(summary.strip()),
        target=target,
        bloated_previous=bloated,
        compact_retry=compact_retry,
    )

    sections: list[str] = []
    if summary.strip():
        sections.append(
            f"[Previous summary]\n<previous-checkpoint>\n{_escape_wrapper_tags(summary.strip())}\n</previous-checkpoint>"
        )
    if transcript.strip():
        sections.append(
            f"[Source messages]\n<conversation-transcript>\n{_escape_wrapper_tags(transcript.strip())}\n</conversation-transcript>"
        )
    sections.append(instruction)
    user_content = "\n\n".join(sections)

    rows = (
        {"role": "system", "content": SUMMARY_SYSTEM_PROMPT},
        {"role": "user", "content": user_content},
    )
    estimated = model.estimate_context_tokens(rows)
    cap = int(window * 0.74) if budget_cap is None else min(int(window * 0.74), budget_cap)
    if estimated > cap:
        raise SummaryError("单个摘要请求超出模型软水位")
    # Codex 通道不发送上限，仍通过同一提示控制长度。
    return ModelRequest(rows, max_output_tokens=min(maximum, max(1, window - estimated)), disable_reasoning=True)


def _build_base_rows(
    model: BoundChatModel,
    summary: str,
    limit: int,
    window: int,
    max_output_tokens: int | None,
    *,
    target_override: int | None = None,
    compact_retry: bool = False,
) -> tuple[dict[str, str], ...]:
    target = target_override if target_override is not None else _summary_target(limit, window, max_output_tokens)
    bloated = _is_bloated_previous(model, summary, target)
    instruction = build_instruction(
        update=bool(summary.strip()),
        target=target,
        bloated_previous=bloated,
        compact_retry=compact_retry,
    )
    parts: list[str] = []
    if summary.strip():
        parts.append(
            f"[Previous summary]\n<previous-checkpoint>\n{_escape_wrapper_tags(summary.strip())}\n</previous-checkpoint>"
        )
    parts.append(instruction)
    return (
        {"role": "system", "content": SUMMARY_SYSTEM_PROMPT},
        {"role": "user", "content": "\n\n".join(parts)},
    )


def _fit_transcript(
    model: BoundChatModel,
    groups: tuple[tuple[Message, ...], ...],
    previous: str,
    limit: int,
    *,
    tool_name: ToolNameResolver | None,
    budget_cap: int | None = None,
    allow_clip_previous: bool = True,
    target_override: int | None = None,
    compact_retry: bool = False,
) -> tuple[str, str, tuple[tuple[Message, ...], ...]]:
    """按 OpenCode 策略渐进降采样以适配摘要窗口（全路径 O(N log N) 且保证真实输入分区一致）。

    优先级：
    1. 保留完整 previous checkpoint，将所有组按 level 0 (FULL) 渲染；
    2. 放不下时从最老的组开始，逐级降采样（先裁工具输出 -> 再省工具输出并裁参数 -> 再仅留用户输入 -> 最后省略整组），
       同一级全部降完再进下一级，永不省略最新一组；采用 O(log N) 二分精确收口避免平方退化；
    3. 仅登记实际进入渲染正文的消息，未发送消息自动落入 omitted_message_ids；
    4. 单组仍超大时预渲染最新组并二分选取最大消息后缀；极端单条超长消息无条件截断至 1000/200 字符；
    5. 仅在 allow_clip_previous=True（硬容量/阻断路径）时允许按比例裁剪 previous checkpoint。
    """
    caps = model.descriptor.capabilities
    window = caps.context_window
    if window is None:
        raise SummaryError("摘要模型缺少已确认的 context_window")
    cap = int(window * 0.74) if budget_cap is None else min(int(window * 0.74), budget_cap)
    ratios = (1.0, 0.5, 0.25, 0.0) if allow_clip_previous else (1.0,)

    def _try_build(summary_text: str, transcript_text: str) -> bool:
        try:
            _ = _build_request(
                model,
                summary_text,
                transcript_text,
                limit,
                budget_cap=cap,
                target_override=target_override,
                compact_retry=compact_retry,
            )
            return True
        except SummaryError:
            return False

    if not groups:
        for ratio in ratios:
            summary_text = previous if ratio == 1.0 or not previous else clip_summary(previous, ratio)
            if _try_build(summary_text, ""):
                return summary_text, "", ()
        raise SummaryError("摘要提示与已有摘要已超过摘要模型容量")

    # 预先按需缓存每个 (group_index, level) 的渲染结果，避免重复渲染。
    cache: dict[tuple[int, int], _RenderedGroup] = {}

    def render_at(idx: int, level: int) -> _RenderedGroup:
        key = (idx, level)
        if key not in cache:
            cache[key] = _render_group(groups[idx], level, tool_name=tool_name)
        return cache[key]

    def assemble(levels: Sequence[int]) -> tuple[str, tuple[tuple[Message, ...], ...]]:
        chunks: list[str] = []
        selected: list[tuple[Message, ...]] = []
        omitted_groups = 0
        for idx, level in enumerate(levels):
            if level >= _LEVEL_OMITTED:
                omitted_groups += 1
                continue
            rendered = render_at(idx, level)
            if rendered.text and rendered.included:
                chunks.append(rendered.text)
                # 精确登记真实参与渲染的消息子集（例如 USER_ONLY 下不包含未发送的 Output/ToolResult）。
                selected.append(rendered.included)
            else:
                omitted_groups += 1
        prefix = (
            f"[{omitted_groups} older batch{'es' if omitted_groups != 1 else ''} omitted due to context limit]\n\n"
            if omitted_groups
            else ""
        )
        return prefix + "\n\n".join(chunks), tuple(selected)

    newest = len(groups) - 1

    # 构造从最老到最新、逐级单调降采样的有序步序列：第 k 步对应前 k 个 (level, idx) 降级操作。
    # 同一 level 内先降 idx=0..newest，永不对 newest 执行 _LEVEL_OMITTED 或清空其全部内容。
    n_groups = len(groups)
    step_ops: list[tuple[int, int]] = []
    for next_level in _TRANSCRIPT_LEVELS[1:]:
        for idx in range(n_groups):
            if idx == newest and next_level == _LEVEL_OMITTED:
                continue
            if idx == newest and next_level == _LEVEL_USER_ONLY and not render_at(idx, next_level).text:
                continue
            step_ops.append((idx, next_level))

    def levels_at_step(step: int) -> list[int]:
        levels = [_LEVEL_FULL] * n_groups
        for idx, lvl in step_ops[:step]:
            if lvl > levels[idx]:
                levels[idx] = lvl
        return levels

    for ratio in ratios:
        summary_text = previous if ratio == 1.0 or not previous else clip_summary(previous, ratio)
        base_est = model.estimate_context_tokens(
            _build_base_rows(
                model,
                summary_text,
                limit,
                window,
                caps.max_output_tokens,
                target_override=target_override,
                compact_retry=compact_retry,
            )
        )
        if base_est >= cap:
            continue

        # 1. 先检查全量（step=0）是否直接放得下（O(N) 渲染 + 1 次校验）。
        transcript_text, selected = assemble(levels_at_step(0))
        if selected and _try_build(summary_text, transcript_text):
            return summary_text, transcript_text, selected

        # 2. 单调性二分查找最小降采样步数（O(log(4N)) 次 assemble/build，彻底消除 O(N^2) 退化）。
        # 先验证最大降采样步数是否可行；若不可行直接跳过到单组后缀保底。
        max_step = len(step_ops)
        max_transcript, max_selected = assemble(levels_at_step(max_step))
        if max_selected and _try_build(summary_text, max_transcript):
            lo, hi = 1, max_step
            best_transcript, best_selected = max_transcript, max_selected
            while lo <= hi:
                mid = (lo + hi) // 2
                cand_transcript, cand_selected = assemble(levels_at_step(mid))
                if cand_selected and _try_build(summary_text, cand_transcript):
                    best_transcript, best_selected = cand_transcript, cand_selected
                    hi = mid - 1
                else:
                    lo = mid + 1
            return summary_text, best_transcript, best_selected

        # 3. 极端保底：最新一组在全旧组省略后仍放不下时，预渲染每条消息并用二分选最大后缀（O(M + log M)）。
        last = groups[newest]
        if not last:
            continue
        omitted_prefix = (
            f"[{n_groups - 1} older batches omitted due to context limit]\n\n"
            if n_groups > 1
            else ""
        )
        for level in (_LEVEL_OUTPUTS_CLIPPED, _LEVEL_OUTPUTS_REMOVED, _LEVEL_USER_ONLY):
            per_msg = [format_message(m, level, tool_name=tool_name) for m in last]
            # 筛选非空消息及其原始位置
            non_empty = [(last[i], per_msg[i]) for i in range(len(last)) if per_msg[i]]
            if not non_empty:
                continue
            lo, hi = 1, len(non_empty)
            best_pair: tuple[str, tuple[Message, ...]] | None = None
            while lo <= hi:
                mid = (lo + hi) // 2
                slice_items = non_empty[-mid:]
                t_text = omitted_prefix + "\n".join(text for _, text in slice_items)
                if _try_build(summary_text, t_text):
                    best_pair = (t_text, tuple(msg for msg, _ in slice_items))
                    lo = mid + 1
                else:
                    hi = mid - 1
            if best_pair is not None:
                return summary_text, best_pair[0], (best_pair[1],)

        # 4. 最小无条件字符兜底（单条超长 Output / Input / Control / ToolCall 均保证可缩至 1000/200 字符）。
        tail_msg = next(
            (m for m in reversed(last) if format_message(m, _LEVEL_FULL, tool_name=tool_name)),
            last[-1],
        )
        base_rendered = format_message(tail_msg, _LEVEL_OUTPUTS_CLIPPED, tool_name=tool_name) or source_text((tail_msg,))
        for clip_len in (1000, 200):
            t_text = omitted_prefix + _clip_text(base_rendered, clip_len)
            if _try_build(summary_text, t_text):
                return summary_text, t_text, ((tail_msg,),)

    raise SummaryError("摘要提示加一条最短消息摘录已超过摘要模型容量")


async def _complete_with_shrink_and_nudge(
    model: BoundChatModel,
    groups: tuple[tuple[Message, ...], ...],
    previous: str,
    limit: int,
    *,
    call: SummaryCall,
    on_delta: StreamCallback | None,
    tool_name: ToolNameResolver | None,
) -> tuple[str, tuple[str, ...], tuple[tuple[Message, ...], ...]]:
    """发送摘要请求；遇超窗按 SHRINK_STEPS 降采样，遇截断(length)有界扩容或压紧目标重试，遇模板偏离自动 NUDGE 纠偏一次。"""
    remaining = call.max_attempts
    nudge_left = call.nudge_retries
    length_left = call.length_retries
    trims = 0
    budget_cap: int | None = None
    first_rejected_est: int | None = None
    last_sent_est: int | None = None
    output_limit_override: int | None = None
    target_override: int | None = None
    length_expanded = False
    compact_retry = False
    attempts: set[str] = set()

    async def observe(value: dict[str, str]) -> None:
        if value.get("call_record_id"):
            attempts.add(value["call_record_id"])
        if on_delta is not None:
            await on_delta(value)

    def _plan_length_recovery(current_output_limit: int, est_input: int) -> bool:
        nonlocal length_left, output_limit_override, target_override, length_expanded, compact_retry
        if length_left < 1 or (call.trim and remaining < 1):
            return False
        caps = model.descriptor.capabilities
        window = caps.context_window
        if window is None:
            return False
        headroom_cap = min(LENGTH_HEADROOM_CAP, caps.max_output_tokens or LENGTH_HEADROOM_CAP)
        available = max(1, window - est_input)
        expanded = min(current_output_limit * 2, headroom_cap, available)
        if not length_expanded and expanded > current_output_limit:
            length_expanded = True
            length_left -= 1
            output_limit_override = expanded
            logger.warning(
                "摘要输出触及长度上限(reason=length action=expand_output model=%s prev=%d next=%d est_in=%d rem=%d)",
                model.descriptor.model_id,
                current_output_limit,
                expanded,
                est_input,
                remaining,
            )
            return True
        if not compact_retry:
            compact_retry = True
            length_left -= 1
            base_target = (
                target_override
                if target_override is not None
                else _summary_target(limit, window, caps.max_output_tokens)
            )
            halved = max(1, base_target // 2)
            target_override = max(MIN_COMPACT_TARGET_TOKENS, halved) if base_target >= MIN_COMPACT_TARGET_TOKENS else halved
            logger.warning(
                "摘要输出触及长度上限(reason=length action=compact_target model=%s out_limit=%d next_target=%d est_in=%d rem=%d)",
                model.descriptor.model_id,
                current_output_limit,
                target_override,
                est_input,
                remaining,
            )
            return True
        return False

    while True:
        summary_text, transcript_text, selected = _fit_transcript(
            model,
            groups,
            previous,
            limit,
            tool_name=tool_name,
            budget_cap=budget_cap,
            allow_clip_previous=call.trim,
            target_override=target_override,
            compact_retry=compact_retry,
        )
        base_req = _build_request(
            model,
            summary_text,
            transcript_text,
            limit,
            budget_cap=budget_cap,
            target_override=target_override,
            output_limit_override=output_limit_override,
            compact_retry=compact_retry,
        )
        sent_est = model.estimate_context_tokens(base_req.messages)
        last_sent_est = sent_est
        attempts.clear()
        request = replace(
            base_req,
            request_key=uuid4().hex,
            max_attempts=max(1, remaining),
            max_retry_wait=SUMMARY_MAX_RETRY_WAIT,
            on_delta=observe,
        )
        try:
            response = await model.complete(request)
        except (RuntimeError, TimeoutError) as failure:
            remaining -= max(1, len(attempts))
            if (not call.trim or remaining < 1 or trims >= MAX_SUMMARY_TRIMS
                    or not ModelError.matches(failure, ContextLengthError)):
                raise
            # 锚定首次拒绝基线（避免复合衰减），同时保证每次新预算严格小于上一次实际发送量。
            if first_rejected_est is None:
                first_rejected_est = sent_est
            next_cap = int(first_rejected_est * SHRINK_STEPS[trims])
            if last_sent_est is not None and next_cap >= last_sent_est:
                next_cap = int(last_sent_est * 0.85)
            budget_cap = max(1, next_cap)
            trims += 1
            logger.warning("摘要请求被 %s 判超窗，按比例 %.2f 渐进降采样后第 %d 次重试",
                           model.descriptor.model_id, SHRINK_STEPS[trims - 1], trims)
            continue

        remaining -= max(1, len(attempts))
        if response.finish_reason == "length":
            if _plan_length_recovery(request.max_output_tokens, sent_est):
                continue
            raise SummaryError("摘要生成未正常完成：length")
        # 其他异常终止直接报错；tool_calls 视作偏离指令可走 NUDGE 纠偏。
        if response.finish_reason not in (None, "stop", "tool_calls"):
            raise SummaryError(f"摘要生成未正常完成：{response.finish_reason}")
        text = (response.content or "").strip()
        if response.call_record_id is None:
            raise SummaryError("摘要响应缺少成功模型调用出处")
        if not response.tool_calls and response.finish_reason in (None, "stop") and _matches_template(text):
            return text, (response.call_record_id,), selected

        # OpenCode 式 NUDGE 纠偏：模板不合规或模型误调用工具时，独立使用 nudge_left（阻断路径受 remaining 约束）。
        can_nudge = nudge_left >= 1 and (not call.trim or remaining >= 1)
        if can_nudge:
            nudge_left -= 1
            caps = model.descriptor.capabilities
            window = caps.context_window
            if window is not None:
                effective_cap = int(window * 0.74) if budget_cap is None else min(int(window * 0.74), budget_cap)
                # 仅保留极短的错误回复片段（或工具调用占位），防止 NUDGE 突破已验证容量预算。
                bad_preview = _clip_text(text, 400) if text else "(试图调用工具，未输出文本)"
                nudged_rows = (
                    *base_req.messages,
                    {"role": "assistant", "content": bad_preview},
                    {"role": "user", "content": NUDGE_PROMPT},
                )
                nudged_est = model.estimate_context_tokens(nudged_rows)
                if nudged_est > effective_cap:
                    # 若加入错误回复超出预算，则直接把 NUDGE 追加到原 user 消息末尾（不带错误回复）再核对。
                    nudged_rows = (
                        base_req.messages[0],
                        {"role": "user", "content": f"{base_req.messages[1]['content']}\n\n{NUDGE_PROMPT}"},
                    )
                    nudged_est = model.estimate_context_tokens(nudged_rows)
                if nudged_est <= min(window - 512, effective_cap + 256):
                    logger.warning("摘要响应未命中结构模板或包含工具调用，向 %s 发送一次 NUDGE 纠偏", model.descriptor.model_id)
                    attempts.clear()
                    generation_cap = (
                        output_limit_override
                        if output_limit_override is not None
                        else _initial_output_limit(limit, caps.max_output_tokens)
                    )
                    maximum = min(generation_cap, caps.max_output_tokens or generation_cap)
                    nudged_req = ModelRequest(
                        nudged_rows,
                        max_output_tokens=min(maximum, max(1, window - nudged_est)),
                        disable_reasoning=True,
                        request_key=uuid4().hex,
                        max_attempts=1,
                        max_retry_wait=SUMMARY_MAX_RETRY_WAIT,
                        on_delta=observe,
                    )
                    try:
                        retry = await model.complete(nudged_req)
                    except (RuntimeError, TimeoutError) as nudge_err:
                        remaining -= max(1, len(attempts))
                        if (call.trim and remaining >= 1 and trims < MAX_SUMMARY_TRIMS
                                and ModelError.matches(nudge_err, ContextLengthError)):
                            if first_rejected_est is None:
                                first_rejected_est = nudged_est
                            budget_cap = max(1, int(first_rejected_est * SHRINK_STEPS[trims]))
                            trims += 1
                            logger.warning("NUDGE 请求被 %s 判超窗，缩减预算后重试", model.descriptor.model_id)
                            continue
                        raise
                    remaining -= max(1, len(attempts))
                    if retry.finish_reason == "length":
                        if _plan_length_recovery(nudged_req.max_output_tokens, nudged_est):
                            continue
                        raise SummaryError("摘要生成未正常完成：length")
                    if (retry.finish_reason in (None, "stop") and not retry.tool_calls
                            and retry.call_record_id is not None):
                        retry_text = (retry.content or "").strip()
                        if _matches_template(retry_text):
                            return retry_text, (retry.call_record_id,), selected

        if response.tool_calls or not text:
            raise SummaryError("摘要响应必须有正文且不能包含工具调用")
        raise SummaryError("摘要响应未按要求的结构化模板输出")


async def _summarize(
    model: BoundChatModel,
    groups: tuple[tuple[Message, ...], ...],
    previous: str,
    limit: int,
    *,
    call: SummaryCall,
    on_delta: StreamCallback | None,
    tool_name: ToolNameResolver | None,
) -> tuple[str, tuple[str, ...], tuple[tuple[Message, ...], ...]]:
    """输入先渐进降采样适配摘要模型；超窗按比例收缩重排，模板偏离自动纠偏一次。"""
    return await _complete_with_shrink_and_nudge(
        model, groups, previous, limit, call=call, on_delta=on_delta, tool_name=tool_name,
    )


async def summarize(
    groups: tuple[tuple[Message, ...], ...],
    *,
    previous: str,
    limit: int,
    model: BoundChatModel,
    fallback: BoundChatModel,
    on_fallback: Callable[[str], Awaitable[None]] | None = None,
    call: SummaryCall = OPTIONAL_SUMMARY,
    on_delta: StreamCallback | None = None,
    tool_name: ToolNameResolver | None = None,
) -> tuple[str, tuple[str, ...], tuple[tuple[Message, ...], ...]]:
    """主模型在本层可恢复的生成失败后，使用本次作用域已固定的 DEFAULT。"""
    try:
        return await _summarize(model, groups, previous, limit, call=call, on_delta=on_delta, tool_name=tool_name)
    except (RuntimeError, TimeoutError, SummaryError) as failure:
        if not recoverable(failure):
            raise
        if fallback.descriptor.binding_id == model.descriptor.binding_id:
            raise
        logger.warning("[fallback] 压缩摘要: 摘要模型 %s 失败，改用已固定的 DEFAULT %s: %s",
                       model.descriptor.model_id, fallback.descriptor.model_id, failure)
        if on_fallback is not None:
            await on_fallback(f"摘要模型 {model.descriptor.model_id} 失败：{failure}；"
                              f"改用 {fallback.descriptor.model_id}")
        return await _summarize(fallback, groups, previous, limit, call=call, on_delta=on_delta, tool_name=tool_name)

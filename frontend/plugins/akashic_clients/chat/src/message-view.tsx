import { LoadToolResult } from "./tool-preview";
import { webTurnTrace } from "./web-turn-trace";
import { parse, postprocess, preprocess } from "micromark";
import {
  historyTranscript,
  collectInlineImageHandles,
  displayArtifactAlt,
  isPartOnlyMessage,
  isTimelinePartVisible,
  needsBeforeReasoningFallback,
  timelineReply,
  timelineText,
  timelineTruncated,
  toolPreview,
  type OwnerPart,
  type ReplyActivity,
  type TimelineAttachment,
  type TimelineMessage,
  type TimelinePart,
  userInput,
} from "./message-timeline";
import {
  Fragment,
  createContext,
  memo,
  startTransition,
  type MouseEvent,
  type ReactNode,
  type TransitionEvent,
  useCallback,
  useContext,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { flowItemFindText, flowRank, historyBlocks, outcomeLabels, timelineAttachmentItem, timelineFlow, type FlowItem } from "./message-flow";
import { AttemptStatus, MessageBody, PacedMessageBody, RetryStatus, RichMarkdownWarmup, ThinkingRow } from "./message-text";
import { PluginUiSlot, pluginSlotAccepts } from "./plugin-ui-runtime";
import { ThinkingPlaceholder } from "./thinking-placeholder";
import type { AgentBlock, ChatMessage, ToolBlock } from "./chat-message";
import { InlineMessageImage, MessageAttachmentFigure, MessageAttachments, UserPlainText, attachmentOrigin } from "./message-attachments";
import { Message, MessageContent } from "@/components/ai-elements/message";
import { messageNeedsMarkdown } from "@/message-rendering-policy";
import { slotFallbackDeferred, usePluginUiCatalogVersion } from "./plugin-ui-catalog";
import {
  Disclosure,
  SeparatorDisclosure,
  ToolResultContent,
  formatToolDuration,
  keepAt,
  prefersReducedMotion,
  useStickyDisclosure,
} from "./tool-result-view";
import { Brain, ChevronDown, Gauge, Minimize2, Wrench } from "lucide-react";
import { TaskBatchCard, TaskCard, groupTaskBatches, toolTaskSummary } from "./task-cards";
import { FindRegionCount, useFindRegion } from "./thread-find";
import { SentAttachments } from "./attachment-card";
import { MessageReplyReference } from "./message-actions";
import {
  ToolDetailSurface,
  ToolStepSummary,
  agentBlockFindText,
  toolDescription,
  toolDetailFindText,
  toolErrorHeadline,
  toolHasDetails,
} from "./tool-details";

/** 草稿复用聊天的等待和思考组件，提交后由相同样式的历史行接替。 */
type StreamingInlineSegment =
  | { kind: "text"; key: string; content: string }
  | { kind: "image"; key: string; attachment: TimelineAttachment; alt: string }
  | { kind: "pending-image"; key: string };

const STREAMING_PARTIAL_TAG = /^ {0,3}<partial_answer>[ \t]*(?:\r?\n|$)/;
const STREAMING_INLINE_IMAGE_RE = /!\[([^\]\r\n]*)\]\(artifact:\/\/(img-\d+-\d+)\)/g;

// 与落库解码一样，代码、引用和转义示例保留为原文。普通增量无图片时跳过 Markdown 解析。
function streamingLiterals(text: string) {
  const events = postprocess(parse().document().write(preprocess()(text, undefined, true)));
  return events.flatMap(([action, token]) => action === "enter"
    && ["codeFenced", "codeIndented", "codeText", "blockQuote", "characterEscape"].includes(token.type)
    ? [token] : []);
}

function pendingImageTail(tail: string): boolean {
  if (/[\r\n]/.test(tail)) return false;
  const end = tail.indexOf("]");
  if (end < 0) return tail.length <= 160;
  const url = tail.slice(end + 1);
  return "(artifact://img-".startsWith(url) || /^\(artifact:\/\/img-\d+(?:-\d*)?$/.test(url);
}

function parseStreamingInlineSegments(
  rawText: string,
  knownImages: ReadonlyMap<string, TimelineAttachment>,
  streaming: boolean,
): StreamingInlineSegment[] {
  if (streaming && "<partial_answer>".startsWith(rawText.replace(/^ {0,3}/, ""))) return [];
  let text = rawText.replace(STREAMING_PARTIAL_TAG, "");
  const tailIdx = text.lastIndexOf("![");
  if (tailIdx < 0) return text ? [{ kind: "text", key: "t:0", content: text }] : [];
  const literals = streamingLiterals(text);
  const protectedRange = (start: number, end: number) =>
    literals.some((token) => token.start.offset < end && token.end.offset > start);
  const pending = streaming && pendingImageTail(text.slice(tailIdx)) && !protectedRange(tailIdx, text.length);
  if (pending) text = text.slice(0, tailIdx);
  const segments: StreamingInlineSegment[] = [];
  let cursor = 0;
  for (const match of text.matchAll(STREAMING_INLINE_IMAGE_RE)) {
    const start = match.index;
    const end = start + match[0].length;
    if (protectedRange(start, end)) continue;
    const alt = match[1].trim();
    const handle = match[2];
    const attachment = knownImages.get(handle);
    if (start > cursor) segments.push({ kind: "text", key: `t:${cursor}`, content: text.slice(cursor, start) });
    segments.push(attachment
      ? { kind: "image", key: `img:${attachment.artifact_id}:${start}`, attachment, alt }
      : { kind: "text", key: `missing:${start}`, content: `[图片不可用：${alt || handle}]` });
    cursor = end;
  }
  if (cursor < text.length) segments.push({ kind: "text", key: `t:${cursor}`, content: text.slice(cursor) });
  if (pending) segments.push({ kind: "pending-image", key: "pending-image" });
  return segments;
}

function StreamingInlineDraft({ turnId, content, streaming, knownImages, onError }: {
  turnId?: string;
  content: string;
  streaming: boolean;
  knownImages: ReadonlyMap<string, TimelineAttachment>;
  onError?: (error: unknown) => void;
}) {
  const segments = useMemo(
    () => parseStreamingInlineSegments(content, knownImages, streaming),
    [content, knownImages, streaming],
  );
  if (!segments.length) return null;
  if (segments.length === 1 && segments[0].kind === "text") {
    return <PacedMessageBody turnId={turnId} content={segments[0].content} streaming={streaming} onError={onError} />;
  }
  const lastTextIdx = segments.reduce((acc, seg, idx) => (seg.kind === "text" ? idx : acc), -1);
  return (
    <>
      {segments.map((seg, idx) =>
        seg.kind === "text" ? (
          <PacedMessageBody turnId={turnId} key={seg.key} content={seg.content} streaming={streaming && idx === lastTextIdx} onError={onError} />
        ) : seg.kind === "image" ? (
          <InlineMessageImage key={seg.key} attachment={seg.attachment} alt={seg.alt} />
        ) : (
          <div key={seg.key} className="inline-image-pending" role="status">正在插入图片…</div>
        ),
      )}
    </>
  );
}

export function ReplyActivityView({ activity, committed, onError, onStop, processMessages = [], toolResults = new Map(), inlineImages, inputStarts = new Map(), refreshToken, standalone = false }: {
  activity: ReplyActivity;
  standalone?: boolean;
  onStop?: () => void;
  inputStarts?: ReadonlyMap<string, number>;
  refreshToken?: string;
  committed: ReadonlySet<string>;
  processMessages?: TimelineMessage[];
  toolResults?: ReadonlyMap<string, TimelineMessage>;
  inlineImages?: ReadonlyMap<string, TimelineAttachment>;
  onError?: (error: unknown) => void;
}) {
  // 展示保留最后草稿直到同 ID 落库；provider 退出预览 scope 不让正文倒退。
  const [lastPreview, setLastPreview] = useState(activity.preview);
  if (activity.preview && activity.preview !== lastPreview) setLastPreview(activity.preview);
  const preview = activity.preview ?? (activity.active ? lastPreview : null);
  const draft = preview && !committed.has(preview.message_id) ? preview : null;
  // A draft delta changes the preview, not the already committed steps.
  const flow = useMemo(() => timelineFlow(processMessages, undefined, toolResults, activity.active),
    [processMessages, toolResults, activity.active]);
  const text = draft?.text ?? "";
  useLayoutEffect(() => {
    if (draft && !standalone) webTurnTrace.committed(draft.message_id);
  }, [draft, standalone]);
  // 重试中的整次尝试都显示一行进度；退避等待仍由状态卡负责。
  const statusText = draft?.compaction_status || draft?.retry_status;
  const attemptLine = activity.active && draft?.attempt && !statusText
    ? <AttemptStatus attempt={draft.attempt} onStop={onStop} /> : null;
  const beforeReasoning = useCallback((message: TimelineMessage) => !standalone && needsBeforeReasoningFallback(message, inputStarts)
    ? <PluginUiSlot name="turn.before_reasoning" sessionId={message.session_id} messageId={message.id}
      block={{ source: message.source }} refreshToken={refreshToken} /> : null, [standalone, inputStarts, refreshToken]);
  if (preview && !draft && !processMessages.length) return null;
  return <div className="message-row agent-row reply-activity" data-reply-handle={activity.handle}
    data-preview-message-id={draft?.message_id} aria-busy={activity.active}>
    <div className="agent-content" data-akashic-private="container">
      <TimelineProcess flow={flow} draftThinking={draft?.thinking} draftThinkingActive={activity.active && !text}
        draftLead={attemptLine} beforeReasoning={beforeReasoning}
        partView={flow.some((item) => item.kind === "part") ? {
          attachment: (id, owner, part) => {
            const ref = (owner?.attachments ?? processMessages.flatMap((m) => m.attachments)).find((item) => item.artifact_id === id);
            if (!ref) return null;
            const alt = owner && part && ref.kind === "image" ? displayArtifactAlt(owner, part) : undefined;
            if (alt !== undefined) return <InlineMessageImage key={id} attachment={ref} alt={alt} />;
            return <SentAttachments items={[timelineAttachmentItem(ref)]} />;
          },
          lookupMessage: (id) => processMessages.find((m) => m.id === id),
          onNavigate: () => {},
          onError,
          canLoadReferences: false,
        } : undefined} />
      {activity.active && statusText ? <RetryStatus text={statusText} attempt={draft?.attempt} onStop={onStop} /> : null}
      {activity.active && !statusText && !text && !draft?.thinking && !flow.length ? <ThinkingPlaceholder /> : null}
      {text ? <StreamingInlineDraft turnId={draft?.message_id} content={text} streaming={Boolean(draft?.text) && activity.active}
        knownImages={inlineImages ?? collectInlineImageHandles([...toolResults.values()])} onError={onError} />
        : activity.active ? <RichMarkdownWarmup /> : null}
    </div>
  </div>;
}

export const ChatMessageView = memo(function ChatMessageView({
  message,
  leadingContent,
  attachmentContent,
  processStartContent,
  beforeProcessBlock,
  answerEndContent,
  onCopyToolDetail,
  onError,
  deferRichContent = false,
  waitingForResponse = false,
}: {
  message: ChatMessage;
  waitingForResponse?: boolean;
  leadingContent?: ReactNode;
  attachmentContent?: ReactNode;
  processStartContent?: ReactNode;
  beforeProcessBlock?: (block: AgentBlock, index: number) => ReactNode;
  answerEndContent?: ReactNode;
  onCopyToolDetail?: (text: string) => void;
  onError?: (error: unknown) => void;
  deferRichContent?: boolean;
}) {
  const attachments = attachmentContent !== undefined
    ? attachmentContent
    : message.attachments?.length
      ? <MessageAttachments attachments={message.attachments} pending={message.delivery === "sending"} />
      : null;
  if (message.role === "user") {
    // 附件在气泡上方、气泡外（Desktop 同款）：气泡只包文字，只发附件时不留一个空气泡。
    // 随附的输入部件（例如会话引用）同理：只发引用时也要有一行说明，否则等待服务端确认期间是空气泡。
    const parts = message.parts?.map((part, index) => <OwnerPartView key={index} part={{ ...part, display: "part" }} silent />);
    return (
      <Message from="user" className="message-row user-row" data-akashic-private="container">
        {attachments}
        {parts}
        {leadingContent || message.content ? <MessageContent className="user-bubble" data-akashic-private="container">
          {leadingContent}
          {message.content ? (
            <UserTextClamp enabled>
              {message.streaming !== true && !messageNeedsMarkdown(message.content)
                ? <UserPlainText text={message.content} />
                : <MessageBody
                  content={message.content}
                  streaming={message.streaming === true}
                  deferRichContent={deferRichContent}
                  onError={onError}
                />}
            </UserTextClamp>
          ) : null}
        </MessageContent> : null}
      </Message>
    );
  }

  return (
    <Message from="assistant" className="message-row agent-row">
      <MessageContent className="agent-content" data-akashic-private="container">
        {leadingContent}
        {message.blocks.length ? (
          <ProcessTrace
            blocks={message.blocks}
            streaming={message.streaming === true}
            interrupted={message.interrupted === true}
            durationMs={message.durationMs}
            startContent={processStartContent}
            beforeBlock={beforeProcessBlock}
            onCopyToolDetail={onCopyToolDetail}
          />
        ) : null}
        {waitingForResponse && message.streaming && !message.content && message.blocks.length === 0 ? <ThinkingPlaceholder /> : null}
        {attachments}
        {message.content ? (
          <MessageBody
            content={message.content}
            streaming={message.streaming === true}
            deferRichContent={deferRichContent}
            onError={onError}
          />
        ) : null}
        {answerEndContent}
      </MessageContent>
    </Message>
  );
});

// owner 部件交给认领该 kind 的 message.part 插槽；插件还在加载时先留空，确实没人认领才写“无法展示”。
function OwnerPartView({ part, origin, standalone = false, silent = false }: {
  part: OwnerPart;
  origin?: TimelineMessage;
  standalone?: boolean;
  /** 发送中消息随附的部件多数只给模型看（模型选择等），没人认领时不占行。 */
  silent?: boolean;
}) {
  usePluginUiCatalogVersion();
  const block = useMemo(() => ({ kind: part.kind, value: part.value, standalone }), [part, standalone]);
  return <PluginUiSlot name="message.part" quiet sessionId={origin?.session_id ?? ""} messageId={origin?.id ?? ""} block={block}
    fallback={silent || slotFallbackDeferred("message.part") ? null : <p className="timeline-state">无法展示此内容</p>} />;
}

/** 上下文提示是本轮请求的诊断，与思考行同级：收起时一行摘要，展开看全文；压缩完成提示复用分隔条视觉。 */
function ContextNoticeRow({ text }: { text: string }) {
  const [open, setOpen] = useState(false);
  if (text.startsWith("已压缩会话")) {
    const paren = text.indexOf("（");
    const headline = paren > 0 ? text.slice(0, paren) : text;
    const detail = paren > 0 && text.endsWith("）") ? text.slice(paren + 1, -1) : text;
    return <SeparatorDisclosure icon={<Minimize2 size={12} />} label={headline}>
      <p className="separator-disclosure__text">{detail}</p>
    </SeparatorDisclosure>;
  }
  return <div className="context-notice" data-disclosure-root="" data-open={open || undefined}>
    <button type="button" className="process-trigger" data-disclosure-trigger="" aria-expanded={open}
      onClick={() => setOpen((current) => !current)}>
      <Gauge className="process-trigger-icon" size={14} aria-hidden="true" />
      <span className="process-trigger-summary">{text}</span>
      <ChevronDown className={`process-chevron${open ? " open" : ""}`} size={14} aria-hidden="true" />
    </button>
    <Disclosure open={open}>
      <p className="process-content process-text" role="status">{text}</p>
    </Disclosure>
  </div>;
}

interface FlowPartViewProps {
  attachment: (id: string, owner?: TimelineMessage, part?: TimelinePart) => ReactNode;
  lookupMessage: (id: string) => TimelineMessage | undefined;
  onNavigate: (id: string, partIndex?: number) => void;
  onError?: (error: unknown) => void;
  canLoadReferences: boolean;
}

function FlowTool({ block, onCopyDetail }: { block: ToolBlock; onCopyDetail?: (text: string) => void }) {
  const { version } = usePluginUiCatalogVersion();
  const task = toolTaskSummary(block, version);
  return task ? <TaskCard block={block} task={task} onCopyDetail={onCopyDetail} />
    : <ToolStep block={block} active={block.status === "input-available"} onCopyDetail={onCopyDetail} />;
}

const FlowItemView = memo(function FlowItemView({ item, onCopyToolDetail, partView }: {
  item: FlowItem;
  onCopyToolDetail?: (text: string) => void;
  partView?: FlowPartViewProps;
}) {
  const content = item.kind === "thinking" ? <ThinkingRow content={item.content} streaming={false} />
    : item.kind === "tool" ? <FlowTool block={item.block} onCopyDetail={onCopyToolDetail} />
    : item.kind === "notice" ? <ContextNoticeRow text={item.text} />
    : item.kind === "owner-part" ? <OwnerPartView part={item.part} origin={item.origin} />
    : item.kind === "narration" ? <div className="timeline-narration">
      <MessageBody content={item.text} streaming={false} deferRichContent onError={partView?.onError} />
    </div>
    : partView ? <TimelinePartView part={item.part} origin={item.origin} {...partView} /> : null;
  return (
    <div className={`flow-item flow-${item.kind}`} data-process-message-id={item.origin.id}
      data-find-body={item.part.kind === "text" && (item.kind === "part" || item.kind === "narration") ? item.origin.id : undefined}
      data-part-index={item.index} tabIndex={-1}>
      {content}
    </div>
  );
}, (previous, next) => {
  // timelineFlow builds new wrappers. Only tools have a separate live result.
  const { item, partView } = next;
  const old = previous.item;
  if (item.kind !== old.kind || item.origin !== old.origin || item.part !== old.part || item.key !== old.key) return false;
  if (item.kind === "tool") return item === old && previous.onCopyToolDetail === next.onCopyToolDetail;
  if (item.kind === "part" && item.part.kind !== "text") return previous.partView === partView;
  return Boolean(previous.partView) === Boolean(partView) && previous.partView?.onError === partView?.onError;
});

/** 过程按「步骤」折叠，思考也算一步：思考/shell/思考/read/思考/write 只留最后三步，
    前三个（含思考）收进一行可展开的计数。运行中的工具不参与折叠，保持逐行可见——
    注意力总在最近发生的事上。 */
const VISIBLE_STEP_TAIL = 3;

// 展开一个几百步的轮次或折叠组，会在同一个任务里建出上万个节点（长会话在手机上点一下卡 2–3 秒，#2340）。
// 用户点开时先挂前一屏，其余每帧以过渡优先级续挂一批，输入不被阻塞；查找展开要在下一帧按序号定位命中，仍一次挂全。
const REVEAL_FIRST = 24;
const REVEAL_STEP = 40;
type RevealMode = false | "progressive" | "all";
const RevealAllContext = createContext(true);

function ProgressiveItems({ children }: { children: ReactNode[] }) {
  const all = useContext(RevealAllContext);
  const [count, setCount] = useState(REVEAL_FIRST);
  const total = children.length;
  const shown = all ? total : Math.min(count, total);
  useEffect(() => {
    if (shown >= total) return;
    const frame = requestAnimationFrame(() => startTransition(() => setCount((value) => value + REVEAL_STEP)));
    return () => cancelAnimationFrame(frame);
  }, [shown, total]);
  return <>{shown < total ? children.slice(0, shown) : children}</>;
}

/** 运行中的工具不能收：它自己要保持可见，也切断折叠区间，避免把「正在跑」藏进计数里。
    耗时只汇总被折叠的那些，且要求它们全都有耗时——思考块没有耗时字段，只加部分成员的
    ms 会让「4 个更早步骤 120ms」读成整组只花了 120ms。 */
function groupProcessSteps<T>(
  items: T[],
  step: (item: T) => { foldable: boolean; ms?: number },
): (T | { members: T[]; durationMs?: number })[] {
  const result: (T | { members: T[]; durationMs?: number })[] = [];
  let run: { item: T; ms?: number }[] = [];
  const flush = () => {
    if (run.length > VISIBLE_STEP_TAIL) {
      const head = run.slice(0, run.length - VISIBLE_STEP_TAIL);
      const allTimed = head.every((entry) => entry.ms !== undefined);
      result.push({
        members: head.map((entry) => entry.item),
        durationMs: allTimed ? head.reduce((total, entry) => total + (entry.ms ?? 0), 0) : undefined,
      });
      result.push(...run.slice(-VISIBLE_STEP_TAIL).map((entry) => entry.item));
    } else {
      result.push(...run.map((entry) => entry.item));
    }
    run = [];
  };
  for (const item of items) {
    const info = step(item);
    if (!info.foldable) { flush(); result.push(item); continue; }
    run.push({ item, ms: info.ms });
  }
  flush();
  return result;
}

/** 收起的工具组：一行 caret + 计数，语序跟 Claude 的 "Show N earlier steps" 一致；
    展开后逐行恢复原行和详情，再收起时同一行回到原处。 */
function CollapsedToolGroup({ count, durationMs, findText, children }: {
  count: number;
  durationMs?: number;
  findText: () => string;
  children: ReactNode;
}) {
  const { open, sticky, rowRef, toggle, setOpen } = useStickyDisclosure();
  // 成员先进 DOM 或由 @starting-style 提供起始帧；悬停/聚焦提前挂载可省去点击当帧创建子树的开销。
  const [mounted, setMounted] = useState<RevealMode>(false);
  const prefetch = () => setMounted((value) => value || "progressive");
  // 指针点按（detail≥1）分批挂；键盘与程序化点击（查找/引用定位在下一帧找目标）一次挂全。
  const reveal = (event: MouseEvent) => { if (event.detail === 0) setMounted("all"); else prefetch(); };
  const matches = useFindRegion(rowRef, open, findText, (next) => { setMounted("all"); setOpen(next); });
  return (
    <div className={`tool-group${sticky ? " is-open" : ""}`}>
      <div ref={rowRef} className={`tool-step-sticky${sticky ? " is-open" : ""}`}>
        <button
          type="button"
          data-perf="chat.tool.toggle" className="tool-step-summary tool-group-summary"
          aria-expanded={open}
          onPointerEnter={prefetch}
          onFocus={prefetch}
          onClick={(event) => { reveal(event); toggle(); }}
        >
          <span className="tool-step-heading">
            <span className="tool-step-title">
              {/* 箭头在前、计数在后：一眼看出这一行是折叠入口，而不是一条已完成记录。 */}
              <ChevronDown className={`tool-group-caret ${open ? "open" : ""}`} size={14} aria-hidden="true" />
              <span>{count} 个更早步骤</span>
            </span>
            <span className="tool-step-description"><FindRegionCount count={matches} /></span>
            <span className="tool-step-state">
              {durationMs !== undefined ? formatToolDuration(durationMs) : ""}
            </span>
          </span>
        </button>
      </div>
      <Disclosure open={open}>
        {mounted ? <RevealAllContext.Provider value={mounted === "all"}>
          <div className="tool-group-items">{children}</div>
        </RevealAllContext.Provider> : null}
      </Disclosure>
    </div>
  );
}

/** 历史与实时回复共用一条流，过程项继续引用原消息和 part。 */
interface ProcessProps {
  flow: FlowItem[];
  draftThinking?: string;
  /** 紧贴在草稿思考之前的一行（重试进度），属于当前草稿而不是已提交的过程。 */
  draftLead?: ReactNode;
  /** 草稿思考是否仍在进行：正文开始输出（或本轮已停）时思考已经结束，标题改成"已思考"，不再与正文同时显示"正在思考"。 */
  draftThinkingActive?: boolean;
  /** 本轮摘要里已经收过一次：展开后直接逐行，不再套一层"已执行 N 个工具"。 */
  groupTools?: boolean;
  beforeReasoning?: (message: TimelineMessage) => ReactNode;
  onCopyToolDetail?: (text: string) => void;
  partView?: FlowPartViewProps;
}

const TimelineProcess = memo(function TimelineProcess(props: ProcessProps) {
  return props.flow.some(item => item.kind === "tool")
    ? <ToolProcess {...props} /> : <ProcessSteps {...props} version={0} />;
});

function ToolProcess(props: ProcessProps) {
  const { version } = usePluginUiCatalogVersion();
  return <ProcessSteps {...props} version={version} />;
}

function ProcessSteps({ version, flow, draftThinking = "", draftThinkingActive = false, draftLead, groupTools = true, beforeReasoning, onCopyToolDetail, partView }: ProcessProps & { version: number }) {
  // 槽位锚在首个过程项之前；纯文本输出没有过程项时退到流开头，仍由提交消息提供上下文。
  const slotIndex = flow.findIndex((item) => item.kind === "thinking" || item.kind === "tool");
  const slotKey = (slotIndex >= 0 ? flow[slotIndex] : flow[0])?.key ?? null;
  const batched = useMemo(() => groupTaskBatches(flow, version), [flow, version]);
  const grouped = groupTools ? groupProcessSteps(batched, (item) => {
    // 思考也能收：它和工具一样是过程里的一步，展开后照样逐行恢复。
    if (item.kind === "thinking") return { foldable: true };
    if (item.kind === "tool") {
      return { foldable: item.block.status !== "input-available", ms: item.block.durationMs };
    }
    // 旁白、正文与委派任务组不是可折叠的步骤：它们切断折叠区间，自己原样留在流里。
    return { foldable: false };
  }) : batched;
  if (!flow.length && !draftThinking && !draftLead) return null;
  return <>
    <div className="process-trace">
      <ProgressiveItems>{grouped.map((item) => !("kind" in item) ? (
        <Fragment key={`toolgroup-${item.members[0].key}`}>
          {item.members.some((member) => member.key === slotKey) ? beforeReasoning?.(item.members[0].origin) : null}
          <CollapsedToolGroup count={item.members.length} durationMs={item.durationMs}
            findText={() => item.members.map((member) => member.kind === "task-batch" ? "" : flowItemFindText(member)).join("\n")}>
            <ProgressiveItems>{item.members.map((member) => member.kind === "task-batch" ? null : (
              <FlowItemView key={member.key} item={member} onCopyToolDetail={onCopyToolDetail} partView={partView} />
            ))}</ProgressiveItems>
          </CollapsedToolGroup>
        </Fragment>
      ) : item.kind === "task-batch" ? (
        <Fragment key={item.key}>
          {item.members.some(({ item: member }) => member.key === slotKey) ? beforeReasoning?.(item.origin) : null}
          <TaskBatchCard members={item.members} onCopyToolDetail={onCopyToolDetail} />
        </Fragment>
      ) : (
        <Fragment key={item.key}>
          {item.key === slotKey ? beforeReasoning?.(item.origin) : null}
          <FlowItemView item={item} onCopyToolDetail={onCopyToolDetail} partView={partView} />
        </Fragment>
      ))}</ProgressiveItems>
      {draftLead}
      {draftThinking ? <ThinkingRow content={draftThinking} streaming={draftThinkingActive} /> : null}
    </div>
  </>;
}

/** 结束后只收起连续的过程项，正文切断摘要区间，保持原来的阅读顺序。 */
const SettledTurnFlow = memo(function SettledTurnFlow({ flow, startedAt, endedAt, beforeReasoning, partView }: {
  flow: FlowItem[];
  startedAt?: string;
  endedAt: string;
  beforeReasoning?: (message: TimelineMessage) => ReactNode;
  partView: FlowPartViewProps;
}) {
  const isBody = (item: FlowItem) => item.kind === "part" || item.kind === "narration";
  const process = flow.filter((item) => !isBody(item));
  const running = process.some((item) => item.kind === "tool" && item.block.status === "input-available");
  const worthSummary = process.some((item) => item.kind === "tool") || process.length >= 2;
  if (running || !worthSummary) {
    return <TimelineProcess flow={flow} beforeReasoning={beforeReasoning} partView={partView} />;
  }
  const hasPublishedParts = flow.some((item) => item.kind === "part");
  // 1. 有末条回复且前面没有已发布的中间正文（partial_answer）时，它之前的过程连同中途旁白收成一行。
  const answerStart = trailingAnswerStart(flow);
  if (
    answerStart > 0
    && !flow.slice(0, answerStart).some((item) => item.kind === "part")
    && flow.slice(0, answerStart).some((item) => item.kind === "narration")
  ) {
    const head = flow.slice(0, answerStart);
    return <>
      <TurnProcessSummary items={head} durationMs={turnDurationMs(startedAt, endedAt)} lead={beforeReasoning?.(process[0].origin)}>
        <TimelineProcess flow={head} groupTools={false} partView={partView} />
      </TurnProcessSummary>
      <TimelineProcess flow={flow.slice(answerStart)} partView={partView} />
    </>;
  }
  // 2. 存在中间已发布正文（partial_answer）时，只有 part 保持展开并切断过程折叠，narration 并入相邻过程；
  //    没有任何正式回复（只剩旁白）时，旁白照旧不并入过程摘要。
  const groups: { body: boolean; items: FlowItem[] }[] = [];
  for (const item of flow) {
    const body = hasPublishedParts ? item.kind === "part" : isBody(item);
    const previous = groups.at(-1);
    if (previous?.body === body) previous.items.push(item);
    else groups.push({ body, items: [item] });
  }
  const processGroups = groups.filter((group) => !group.body);
  const summarized = (group: { body: boolean; items: FlowItem[] }) => !group.body && (group.items.length > 1 || group.items[0].kind === "tool");
  // 3. 召回槽位只出现一次：流以摘要行开头时并进那一行，否则单独一行；整轮用时不能重复标在每段过程上。
  const recall = beforeReasoning?.(process[0].origin);
  const recallInline = summarized(groups[0]);
  return <>
    {recallInline ? null : recall}
    {groups.map((group, index) => !summarized(group)
      ? <TimelineProcess key={group.items[0].key} flow={group.items} partView={partView} />
      : <TurnProcessSummary key={group.items[0].key} items={group.items} lead={index === 0 && recallInline ? recall : undefined}
          durationMs={processGroups.length === 1 ? turnDurationMs(startedAt, endedAt) : undefined}>
          <TimelineProcess flow={group.items} groupTools={false} partView={partView} />
        </TurnProcessSummary>)}
  </>;
});

// 末条回复（finalId 的正文 part）在流尾连续出现；返回它的起点，没有则返回 -1。
function trailingAnswerStart(flow: FlowItem[]): number {
  let start = flow.length;
  while (start > 0 && flow[start - 1].kind === "part") start -= 1;
  return start < flow.length ? start : -1;
}

function turnDurationMs(startedAt: string | undefined, endedAt: string): number | undefined {
  const elapsed = startedAt ? Date.parse(endedAt) - Date.parse(startedAt) : Number.NaN;
  return Number.isFinite(elapsed) && elapsed >= 1_000 ? elapsed : undefined;
}

function formatTurnDuration(durationMs: number): string {
  const seconds = Math.round(durationMs / 1_000);
  return seconds < 60 ? `${seconds}s` : `${Math.floor(seconds / 60)}m ${seconds % 60}s`;
}

// 摘要写做了哪几类事（最多两类）：「读取文件、搜索网页等 4 步」比「调用 4 个工具」多说了内容。
function toolKindsLabel(tools: ToolBlock[]): string {
  const kinds = [...new Set(tools.map((block) => block.label ?? block.name))];
  const head = kinds.slice(0, 2).join("、") + (kinds.length > 2 ? "等" : "");
  return tools.length === 1 ? head : `${head} ${tools.length} 步`;
}

function ToolSummaryLabel({ tools }: { tools: ToolBlock[] }) {
  const { version } = usePluginUiCatalogVersion();
  return tools.every(block => toolTaskSummary(block, version) !== null)
    ? `委派 ${tools.length} 个任务` : toolKindsLabel(tools);
}

function TurnProcessSummary({ items, durationMs, lead, children }: {
  items: FlowItem[];
  durationMs?: number;
  /** 同一行开头的插件内容（本轮的回想）；它有自己的点按入口，不属于展开按钮。 */
  lead?: ReactNode;
  children: ReactNode;
}) {
  const { open, sticky, rowRef, toggle, setOpen } = useStickyDisclosure();
  // 成员先进 DOM 或由 @starting-style 提供起始帧；悬停/聚焦提前挂载可省去点击当帧创建子树的开销。
  const [mounted, setMounted] = useState<RevealMode>(false);
  const prefetch = () => setMounted((value) => value || "progressive");
  // 指针点按（detail≥1）分批挂；键盘与程序化点击（查找/引用定位在下一帧找目标）一次挂全。
  const reveal = (event: MouseEvent) => { if (event.detail === 0) setMounted("all"); else prefetch(); };
  const findText = useCallback(() => items.map(flowItemFindText).join("\n"), [items]);
  const matches = useFindRegion(rowRef, open, findText, (next) => { setMounted("all"); setOpen(next); });
  const thinking = items.filter((item) => item.kind === "thinking").length;
  const tools = items.filter((item) => item.kind === "tool");
  const failed = tools.filter((item) => item.kind === "tool" && item.block.status === "output-error").length;
  const label = tools.length
    ? <ToolSummaryLabel tools={tools.map(item => item.block)} />
    : thinking ? `思考 ${thinking} 次` : "过程记录";
  const Icon = tools.length ? Wrench : Brain;
  return (
    <div className={`turn-process${sticky ? " is-open" : ""}`}>
      <div ref={rowRef} className={`tool-step-sticky${sticky ? " is-open" : ""}`}>
        {lead ? <div className="turn-process-lead">{lead}</div> : null}
        <button type="button" data-perf="chat.tool.toggle" className="tool-step-summary turn-process-summary" aria-expanded={open}
          onPointerEnter={prefetch} onFocus={prefetch}
          onClick={(event) => { reveal(event); toggle(); }}>
          <span className="tool-step-heading">
            <span className="tool-step-title">
              <Icon className="tool-step-icon" size={14} aria-hidden="true" />
              <span>{label}</span>
            </span>
            <span className="tool-step-description">{failed ? <em className="turn-process-failed">{failed} 个失败</em> : null}<FindRegionCount count={matches} /></span>
            <span className="tool-step-state">
              {durationMs !== undefined ? formatTurnDuration(durationMs) : ""}
            </span>
            <ChevronDown className={`tool-step-chevron ${open ? "open" : ""}`} size={14} aria-hidden="true" />
          </span>
        </button>
      </div>
      <Disclosure open={open}>
        {mounted ? <RevealAllContext.Provider value={mounted === "all"}>
          <div className="turn-process-items">{children}</div>
        </RevealAllContext.Provider> : null}
      </Disclosure>
    </div>
  );
}

/** 图文回复只收纳思考与已完成工具；正文和仍在执行的工具保持可见。 */
function InlineReplyProcess({ messages, toolResults, beforeReasoning }: {
  messages: TimelineMessage[]; toolResults: ReadonlyMap<string, TimelineMessage>;
  beforeReasoning?: (message: TimelineMessage) => ReactNode;
}) {
  const [open, setOpen] = useState(false);
  const [mounted, setMounted] = useState(false);
  const flow = timelineFlow(messages, undefined, toolResults).filter(item => item.kind === "tool" || item.kind === "thinking");
  const running = flow.filter(item => item.kind === "tool" && item.block.status === "input-available");
  const settled = flow.filter(item => !running.includes(item));
  const count = settled.filter(item => item.kind === "tool").length;
  return <div className="inline-reply-process">
    {settled.length ? <div className="context-notice inline-reply-notice" data-disclosure-root="" data-open={open || undefined}>
      <button type="button" className="process-trigger" data-disclosure-trigger="" aria-expanded={open}
        onPointerEnter={() => setMounted(true)} onFocus={() => setMounted(true)}
        onClick={() => { setMounted(true); setOpen((current) => !current); }}>
        {count ? <Wrench className="process-trigger-icon" size={14} aria-hidden="true" />
          : <Brain className="process-trigger-icon" size={14} aria-hidden="true" />}
        <span className="process-trigger-summary">{count ? `思考并调用 ${count} 个工具` : "思考过程"}</span>
        <ChevronDown className={`process-chevron${open ? " open" : ""}`} size={14} aria-hidden="true" />
      </button>
      <Disclosure open={open}>
        {mounted ? <TimelineProcess flow={settled} beforeReasoning={beforeReasoning} /> : null}
      </Disclosure>
    </div> : null}
    <TimelineProcess flow={running} beforeReasoning={beforeReasoning} />
  </div>;
}

/** 保留消息引用与 part 位置，复用原聊天的过程和正文组件。 */
interface TimelineMessageProps {
  message: TimelineMessage;
  /** 本轮用户输入的时间；摘要行据此给出整轮用时。 */
  turnStartedAt?: string;
  /** 本轮还没结束：过程逐行显示，不收摘要。 */
  turnOpen?: boolean;
  hideBody?: boolean;
  canLoadReferences?: boolean;
  toolResults: ReadonlyMap<string, TimelineMessage>;
  renderAttachment?: (attachment: TimelineAttachment) => ReactNode;
  beforeReasoning?: (message: TimelineMessage) => ReactNode;
  processMessages?: TimelineMessage[];
  hideProcess?: boolean;
  inlineReply?: boolean;
  leadingProcess?: TimelineMessage[];
  afterBody?: ReactNode;
  lookupMessage: (id: string) => TimelineMessage | undefined;
  onNavigate: (id: string, partIndex?: number) => void;
  onError?: (error: unknown) => void;
}

export const TimelineMessageView = memo(function TimelineMessageView(props: TimelineMessageProps) {
  return !props.renderAttachment && props.message.attachments.some(ref => ref.kind === "file")
    ? <MessageWithFileSlots {...props} /> : <TimelineRow {...props} />;
});

function MessageWithFileSlots(props: TimelineMessageProps) {
  usePluginUiCatalogVersion();
  return <TimelineRow {...props} />;
}

function TimelineRow({ message, lookupMessage, toolResults, onNavigate, onError, beforeReasoning, afterBody, renderAttachment, hideBody = false, processMessages = [message], hideProcess = false, inlineReply = false, leadingProcess, canLoadReferences = false, turnStartedAt, turnOpen = false }: TimelineMessageProps) {
  const body = message.body;
  if (isPartOnlyMessage(message)) {
    return <div className="message-row part-row">
      {body.kind === "output" ? body.parts.map((part, index) => (
        "display" in part && part.display === "part"
          ? <div key={index} data-part-index={index} tabIndex={-1}><OwnerPartView part={part} origin={message} standalone /></div>
          : null
      )) : null}
    </div>;
  }
  // 未结束轮次仍可有正文；是否最终完成不改变文字的展示类别。
  const flow = hideProcess || inlineReply ? [] : timelineFlow(processMessages, turnOpen ? "" : message.id, toolResults);
  const hasFlow = body.kind === "output" && flow.length > 0;
  const leadingContent = hideProcess || hasFlow || inlineReply ? null : beforeReasoning?.(message);
  const referencedArtifacts = new Set(body.kind === "control" ? [] : body.parts.flatMap((part) =>
    !("display" in part) && part.kind === "artifact_ref" ? [part.value] : []));
  const origin = attachmentOrigin(message, lookupMessage);
  // 单文件成功结果作为回复插图；原始工具数据仍可从过程行查看。
  // 同一结果里的图片是给模型自检的观察（如渲染截图），已在调用卡片里展示，不再进正文。
  const deliveredFiles = message.attachments.filter(ref => ref.kind === "file");
  const attachmentResult = body.kind === "tool_result" && body.outcome === "success" && deliveredFiles.length === 1
    && body.parts.every(part => !("display" in part) && (part.kind === "text" || part.kind === "artifact_ref"));
  const observation = (ref: TimelineAttachment) => attachmentResult && ref.kind === "image";
  const fallback = attachmentResult ? <div className="attachment-description">{body.parts.map((part, index) =>
    part.kind === "text" && !("display" in part) ? <MessageBody key={index} content={part.value}
      streaming={false} deferRichContent onError={onError} /> : null)}
    {!body.parts.some(part => part.kind === "text" && !("display" in part) && part.value.trim())
      ? <p>{deliveredFiles[0].filename ?? "附件"}</p> : null}</div> : null;
  // 插件认领的文件附件（例如网页）在任何消息里都作为插图展示，插件缺席时退回普通附件卡片。
  const figure = (ref: TimelineAttachment) => !renderAttachment && ref.kind === "file"
    && pluginSlotAccepts("message.attachment", { ...ref, origin });
  const attachment = (id: string, owner?: TimelineMessage, part?: TimelinePart) => {
    const source = owner ?? message;
    const ref = source.attachments.find(item => item.artifact_id === id)
      ?? processMessages.flatMap(m => m.attachments).find(item => item.artifact_id === id);
    if (!ref) return null;
    if (renderAttachment) return renderAttachment(ref);
    if (observation(ref)) return null;
    if (attachmentResult || figure(ref)) return <MessageAttachmentFigure attachment={ref} origin={origin}
      sessionId={source.session_id} messageId={source.id}
      fallback={attachmentResult ? fallback : <SentAttachments items={[timelineAttachmentItem(ref)]} />} />;
    const alt = part && ref.kind === "image" ? displayArtifactAlt(source, part) : undefined;
    if (alt !== undefined) return <InlineMessageImage key={id} attachment={ref} alt={alt} />;
    return <SentAttachments items={[timelineAttachmentItem(ref)]} />;
  };
  // 与实时消息同一个容器；用户输入的附件（含正文里的 artifact_ref）全部收进气泡上方的附件条，发出时与刷新后位置一致。
  const input = body.kind === "input";
  const looseAttachments = input ? message.attachments
    : message.attachments.filter((ref) => !referencedArtifacts.has(ref.artifact_id) && !observation(ref));
  const figures = attachmentResult ? looseAttachments : looseAttachments.filter(figure);
  const strip = looseAttachments.filter(ref => !figures.includes(ref));
  // 插图沿正文宽度展示，不进附件条。
  const attachmentList = !looseAttachments.length ? null : <>
    {strip.length ? renderAttachment
      ? strip.map((ref) => <Fragment key={ref.artifact_id}>{renderAttachment(ref)}</Fragment>)
      : <SentAttachments items={strip.map(timelineAttachmentItem)} /> : null}
    {figures.map((ref, index) => <Fragment key={`${ref.artifact_id}:${index}`}>{attachment(ref.artifact_id)}</Fragment>)}
  </>;
  const parts = body.kind === "control" || hasFlow ? null : <UserTextClamp enabled={body.kind === "input"}>{body.parts.map((part, index) => ({ part, index })).sort((left, right) =>
          flowRank(right.part) + Number(right.part.kind === "history.transcript")
          - flowRank(left.part) - Number(left.part.kind === "history.transcript"))
          .map(({ part, index }) => isTimelinePartVisible(part) && !(input && part.kind === "artifact_ref") && !((hideBody || (attachmentResult && !renderAttachment)) && part.kind === "text") && !((hideProcess || inlineReply) && (("display" in part && part.display === "thinking") || part.kind === "tool_call")) && !(hideProcess && part.kind === "history.transcript") ? <div key={index} data-part-index={index} data-find-body={part.kind === "text" ? message.id : undefined} tabIndex={-1}>
          <TimelinePartView part={part} origin={message} toolResult={body.kind === "tool_result" && !attachmentResult} userInput={input} attachment={attachment} lookupMessage={lookupMessage} canLoadReferences={canLoadReferences}
            onNavigate={onNavigate} onError={onError} processStartContent={leadingContent} hideTranscriptProcess={inlineReply} />
        </div> : null)}</UserTextClamp>;
  const emptyBubble = input && !leadingContent && !leadingProcess && !afterBody && body.parts.every((part) => !isTimelinePartVisible(part)
    || (!("display" in part) && (part.kind === "artifact_ref" || (part.kind === "text" && !part.value.trim()))));
  // 不是用户写下的输入（定时任务、唤醒、子代理等任何插件发起）靠左显示成一条事件行。
  const automatic = input && !userInput(message);
  return <div className={`message-row timeline-message timeline-${body.kind}${automatic ? " timeline-automatic" : ""}`}
    data-akashic-private={input ? "container" : undefined}>
    {input ? attachmentList : null}
    {emptyBubble ? null : <div className={automatic ? "automatic-input" : input ? "user-bubble" : "agent-content"} data-akashic-private="container">
      {leadingContent}
      {leadingProcess ? <InlineReplyProcess messages={leadingProcess} toolResults={toolResults}
        beforeReasoning={beforeReasoning} /> : null}
      {hasFlow ? turnOpen
        ? <TimelineProcess flow={flow} beforeReasoning={beforeReasoning}
          partView={{ attachment, lookupMessage, onNavigate, onError, canLoadReferences }} />
        : <SettledTurnFlow flow={flow} startedAt={turnStartedAt} endedAt={message.timestamp}
          beforeReasoning={beforeReasoning}
          partView={{ attachment, lookupMessage, onNavigate, onError, canLoadReferences }} /> : null}
      {body.kind === "control" ? body.action === "failure" ? <p className="timeline-failure">
        {/* 失败就是这一轮的结果：一段话，句首小标题是全块唯一的错误色。 */}
        <strong>{controlLabels[body.action]}</strong>{body.reason}
      </p> : <p className="timeline-control-note">
        {/* 暂停、恢复、放弃是轮次里的一个事件，不是一段回复：一行次级小字即可。 */}
        {controlLabels[body.action]}{body.reason ? ` · ${body.reason}` : ""}
      </p> : body.kind === "tool_result" && !attachmentResult && !lookupMessage(body.call_ref.message_id)
        ? <UnpairedResult message={message} label={outcomeLabels[body.outcome]}>{parts}</UnpairedResult>
        : hasFlow ? null : <>
        {body.kind === "tool_result" && !attachmentResult ? <div className="timeline-result-heading">
          <strong>工具结果 · {outcomeLabels[body.outcome]}</strong>
          <button type="button" onClick={() => onNavigate(body.call_ref.message_id, body.call_ref.part_index)}>
            查看调用
          </button>
        </div> : null}
        {parts}
      </>}
      {timelineTruncated(message) ? <p className="timeline-control-note">回答达到长度上限，已在此中断</p> : null}
      {afterBody}
      {input ? null : attachmentList}
    </div>}
  </div>;
}

// 长输入（粘贴的日志、整段代码）收成约 12 行，下面一行安静的"展开全部"；短输入不受影响。
// 是否溢出取决于当前宽度，只在收起时测量，宽度变化时重测。
// 按最窄阅读宽度（约 12 个汉字一行）粗估行数；含图片、代码块、表格时高度无法从字数推断，一律测量。
function mayExceedClamp(element: HTMLElement): boolean {
  if (element.querySelector("img, pre, table")) return true;
  const lines = (element.textContent ?? "").split("\n")
    .reduce((count, line) => count + Math.max(1, Math.ceil(line.length / 12)), 0);
  return lines >= 12;
}

function UserTextClamp({ enabled, children }: { enabled: boolean; children: ReactNode }) {
  const [expanded, setExpanded] = useState(false);
  const [overflowing, setOverflowing] = useState(false);
  const box = useRef<HTMLDivElement>(null);
  const content = useRef<HTMLDivElement>(null);
  const toggle = useRef<HTMLButtonElement>(null);
  const collapsedHeightRef = useRef<number | null>(null);
  const pendingRef = useRef<{ height: number; expanding: boolean } | null>(null);
  const collapseFrameRef = useRef(0);
  const collapseTimerRef = useRef(0);
  const settleTimerRef = useRef(0);

  // 过渡中（内联 max-height）或展开态测不出“收起后是否溢出”，只在静止的收起态更新，否则收起途中按钮会闪退。
  const measureClamp = useCallback(() => {
    const element = box.current;
    if (!element || element.style.maxHeight || element.dataset.state === "open") return;
    setOverflowing(element.scrollHeight - element.clientHeight > 1);
    collapsedHeightRef.current = element.getBoundingClientRect().height;
  }, []);

  // 过渡收尾：清掉内联高度，回到 CSS 控制后重测一次溢出。
  const settleClamp = useCallback(() => {
    window.clearTimeout(settleTimerRef.current);
    settleTimerRef.current = 0;
    const element = box.current;
    if (!element) return;
    element.style.maxHeight = "";
    element.style.transition = "";
    measureClamp();
  }, [measureClamp]);

  const stopCollapseAnchor = useCallback(() => {
    window.cancelAnimationFrame(collapseFrameRef.current);
    window.clearTimeout(collapseTimerRef.current);
    collapseFrameRef.current = 0;
    collapseTimerRef.current = 0;
  }, []);

  useEffect(() => () => {
    stopCollapseAnchor();
    window.clearTimeout(settleTimerRef.current);
  }, [stopCollapseAnchor]);

  useLayoutEffect(() => {
    const element = box.current;
    const inner = content.current;
    if (!enabled || expanded || !element || !inner) return;
    // 明显不到 12 行的短输入不读几何、不挂观察器：补载历史时这些消息多在跳过渲染的区域里，逐条读 scrollHeight
    // 会逐条强制布局；历史消息带 content-visibility:auto，逐条观察会让长会话滚动多跑布局。
    if (!mayExceedClamp(element)) return;
    const observer = new ResizeObserver(measureClamp);
    observer.observe(element);
    observer.observe(inner);
    return () => observer.disconnect();
  }, [enabled, expanded, measureClamp]);

  useLayoutEffect(() => {
    const element = box.current;
    const inner = content.current;
    const before = pendingRef.current;
    if (!element || !inner || !before) return;
    pendingRef.current = null;
    if (prefersReducedMotion()) {
      element.style.maxHeight = "";
      element.style.transition = "";
      if (!before.expanding) toggle.current?.scrollIntoView({ block: "nearest" });
      return;
    }
    const targetHeight = before.expanding
      ? inner.getBoundingClientRect().height
      : (collapsedHeightRef.current ?? Math.min(before.height, Math.ceil((parseFloat(getComputedStyle(element).lineHeight) || 20) * 12)));
    element.style.transition = "none";
    element.style.maxHeight = `${before.height}px`;
    void element.offsetHeight;
    if (Math.abs(targetHeight - before.height) < 1) {
      settleClamp();
      return;
    }
    // motion-exempt: 长文本折叠的高度过渡：合成写法需要盖板与不透明底色，ADR 0166 已知限制
    element.style.transition = `max-height ${before.expanding ? "var(--ak-sys-duration-expand)" : "var(--ak-sys-duration-snap)"} var(--ak-sys-motion-standard)`;
    element.style.maxHeight = `${targetHeight}px`;
    // transitionend 可能不来（节点被隐藏、过渡被样式打断），到点兜底归位。
    window.clearTimeout(settleTimerRef.current);
    settleTimerRef.current = window.setTimeout(settleClamp, 400);
  }, [expanded, settleClamp]);

  if (!enabled) return <>{children}</>;
  const onToggle = () => {
    const element = box.current;
    const currentHeight = element?.getBoundingClientRect().height ?? 0;
    if (!expanded && element && !element.style.maxHeight) collapsedHeightRef.current = currentHeight;
    const nextExpanded = !expanded;
    pendingRef.current = { height: currentHeight, expanding: nextExpanded };
    stopCollapseAnchor();
    if (!nextExpanded && !prefersReducedMotion()) {
      const toggleBefore = toggle.current?.getBoundingClientRect().top ?? null;
      const tick = () => {
        if (toggleBefore !== null) keepAt(toggle.current, toggleBefore);
        collapseFrameRef.current = window.requestAnimationFrame(tick);
      };
      collapseFrameRef.current = window.requestAnimationFrame(tick);
      collapseTimerRef.current = window.setTimeout(stopCollapseAnchor, 220);
    }
    setExpanded(nextExpanded);
  };
  const onTransitionEnd = (event: TransitionEvent<HTMLDivElement>) => {
    if (event.target !== event.currentTarget || event.propertyName !== "max-height") return;
    stopCollapseAnchor();
    settleClamp();
  };
  return <>
    <div ref={box} className="user-text-clamp" data-state={expanded ? "open" : overflowing ? "clamped" : undefined} onTransitionEnd={onTransitionEnd}>
      <div ref={content}>{children}</div>
    </div>
    {overflowing || expanded ? <button ref={toggle} type="button" className="user-text-toggle"
      aria-expanded={expanded} onClick={onToggle}>{expanded ? "收起" : "展开全部"}</button> : null}
  </>;
}

function TimelinePartView({ part, origin, toolResult = false, userInput = false, attachment, lookupMessage, onNavigate, onError, processStartContent, canLoadReferences, hideTranscriptProcess = false }: {
  canLoadReferences: boolean;
  toolResult?: boolean;
  userInput?: boolean;
  processStartContent?: ReactNode;
  hideTranscriptProcess?: boolean;
  part: TimelinePart;
  /** 部件所在的消息；交给插件插槽的会话与消息身份取自这里。 */
  origin?: TimelineMessage;
  attachment: (id: string, owner?: TimelineMessage, part?: TimelinePart) => ReactNode;
  lookupMessage: (id: string) => TimelineMessage | undefined;
  onNavigate: (id: string, partIndex?: number) => void;
  onError?: (error: unknown) => void;
}) {
  if ("display" in part) return part.display === "part" ? <OwnerPartView part={part} origin={origin} />
    : part.display === "data"
    ? <ToolResultContent value={"rendered" in part ? part.rendered : part.value} />
    : part.display === "thinking" ? part.text ? <ProcessTrace blocks={[{ kind: "thinking", content: part.text }]} streaming={false}
      interrupted={false} startContent={processStartContent} /> : null
    : <p className="timeline-state">无法展示此内容</p>;
  if ("archive" in part) return part.kind === "history.transcript" ? <TimelineTranscript archive={part.archive} hideProcess={hideTranscriptProcess} /> : null;
  switch (part.kind) {
    case "context.notice": return <ContextNoticeRow text={part.value.text} />;
    case "text": return toolResult ? <ToolResultContent value={"rendered" in part ? part.rendered : part.value} />
      : userInput && !messageNeedsMarkdown(part.value) ? <UserPlainText text={part.value} />
      : <MessageBody content={part.value} streaming={false} deferRichContent onError={onError} />;
    case "artifact_ref": return attachment(part.value, origin, part);
    case "reply_ref": {
      const source = lookupMessage(part.value);
      return <MessageReplyReference author={source?.author ?? "原消息"}
        preview={source ? timelineReply(source).preview : ""} unavailable={!source} canLoad={canLoadReferences}
        onNavigate={() => onNavigate(part.value)} />;
    }
    case "tool_call": return <TimelineToolCallRow name={part.name} arguments={part.arguments} />;
  }
}

// 已无前页或独立查看记录时仍可查阅缺少调用的结果，但绝不自动展开原始日志。
function UnpairedResult({ message, label, children }: { message: TimelineMessage; label: string; children: ReactNode }) {
  const [open, setOpen] = useState(false);
  const trigger = useRef<HTMLButtonElement>(null);
  const findText = useCallback(() => timelineText(message), [message]);
  const matches = useFindRegion(trigger, open, findText, setOpen);
  return <div className="timeline-details" data-disclosure-root="" data-open={open || undefined}>
    <button ref={trigger} type="button" className="timeline-details__trigger" data-disclosure-trigger="" aria-expanded={open}
      onClick={() => setOpen(current => !current)}>
      <ChevronDown className={`timeline-details__chevron${open ? " open" : ""}`} size={14} aria-hidden="true" />
      <span>工具结果 · {label}</span><FindRegionCount count={matches} />
    </button>
    <Disclosure open={open}>{open ? toolPreview(message) ? <LoadToolResult preview={message} /> : children : null}</Disclosure>
  </div>;
}

function TimelineToolCallRow({ name, arguments: args }: { name: string; arguments: unknown }) {
  const [open, setOpen] = useState(false);
  return <div className="timeline-details timeline-tool-call" data-disclosure-root="" data-open={open || undefined}>
    <button type="button" className="timeline-details__trigger" data-disclosure-trigger="" aria-expanded={open}
      onClick={() => setOpen((current) => !current)}>
      <ChevronDown className={`timeline-details__chevron${open ? " open" : ""}`} size={14} aria-hidden="true" />
      <span>工具调用 · {name}</span>
    </button>
    <Disclosure open={open}>
      <pre tabIndex={0}>{JSON.stringify(args, null, 2)}</pre>
    </Disclosure>
  </div>;
}

function TimelineTranscript({ archive, hideProcess = false }: { archive: unknown; hideProcess?: boolean }) {
  if (historyTranscript(archive) === null) return <p>这段历史过程暂无法展示。</p>;
  const blocks = historyBlocks(archive).filter((block) => !hideProcess || block.kind === "text");
  return blocks.length ? <ProcessTrace blocks={blocks} streaming={false} interrupted={false} /> : null;
}

const controlLabels = { pause: "已暂停", resume: "已恢复", abandon: "已放弃", failure: "执行失败" };

/** 每个过程项独立成行：思考、工具各自折叠，不共用外框。 */
const ProcessTrace = memo(function ProcessTrace({
  blocks,
  streaming,
  interrupted,
  durationMs,
  startContent,
  beforeBlock,
  onCopyToolDetail,
}: {
  blocks: AgentBlock[];
  streaming: boolean;
  interrupted: boolean;
  durationMs?: number;
  startContent?: ReactNode;
  beforeBlock?: (block: AgentBlock, index: number) => ReactNode;
  onCopyToolDetail?: (text: string) => void;
}) {
  const lastThinkingIndex = blocks.reduce((last, block, index) => block.kind === "thinking" ? index : last, -1);
  const grouped = groupProcessSteps(blocks.map((block, index) => ({ block, index })), (entry) =>
    entry.block.kind === "thinking"
      ? { foldable: true }
      : entry.block.kind === "tool"
      ? { foldable: entry.block.status !== "input-available", ms: entry.block.durationMs }
      : { foldable: false },
  );
  const renderBlock = (block: AgentBlock, index: number) => block.kind === "thinking" ? (
    <ThinkingRow
      content={block.content}
      streaming={streaming && index === lastThinkingIndex}
      duration={index === lastThinkingIndex && durationMs
        ? Math.max(1, Math.round(durationMs / 1000)) : undefined}
    />
  ) : block.kind === "text" ? (
    <div className="timeline-narration"><MessageBody content={block.content} streaming={streaming} deferRichContent /></div>
  ) : (
    <ToolStep
      block={block}
      active={block.status === "input-available"}
      onCopyDetail={onCopyToolDetail}
    />
  );
  return (
    <div className="process-trace">
      {startContent}
      {grouped.map((entry) => "members" in entry ? (
        <CollapsedToolGroup key={`toolgroup-${entry.members[0].index}`} count={entry.members.length} durationMs={entry.durationMs}
          findText={() => entry.members.map((member) => agentBlockFindText(member.block)).join("\n")}>
          {entry.members.map((member) => (
            <Fragment key={member.index}>
              {beforeBlock?.(member.block, member.index)}
              {renderBlock(member.block, member.index)}
            </Fragment>
          ))}
        </CollapsedToolGroup>
      ) : (
        <Fragment key={entry.block.kind === "tool" ? entry.block.callId : `${entry.block.kind}-${entry.index}`}>
          {beforeBlock?.(entry.block, entry.index)}
          {renderBlock(entry.block, entry.index)}
        </Fragment>
      ))}
      {interrupted ? <div className="process-status-line">已中止</div> : null}
    </div>
  );
});

const ToolStep = memo(function ToolStep({
  block,
  active,
  onCopyDetail,
}: {
  block: ToolBlock;
  active: boolean;
  onCopyDetail?: (text: string) => void;
}) {
  const description = toolDescription(block.input);
  const hasDetails = toolHasDetails(block);
  // 失败也默认收起：行尾的红字已说明原因，整段参数与报错由读者自己点开。
  const { open, sticky, rowRef, toggle, setOpen } = useStickyDisclosure();
  const [mounted, setMounted] = useState(false);
  const prefetch = () => setMounted(true);
  const showDetails = open || (mounted && !block.preview);
  const findText = useCallback(() => toolDetailFindText(block), [block]);
  const matches = useFindRegion(rowRef, open, findText, (next) => { setMounted(true); setOpen(next); });
  // 成功是默认结果，不再逐行写"完成"；运行中与失败常驻，耗时只在悬停时出现。
  const failure = block.status === "output-error" ? toolErrorHeadline(block) : "";
  const stateLabel = block.status === "input-available"
    ? "运行中"
    : block.status === "output-unknown"
      ? "状态未知"
    : block.status === "output-error"
      ? <span className="tool-step-error">{failure ? `失败 · ${failure}` : "失败"}</span>
      : block.durationMs === undefined
        ? ""
        : formatToolDuration(block.durationMs);
  const quietState = block.status === "output-available";

  return (
    <div
      className={`tool-step ${active ? "active" : ""} ${block.status === "output-error" ? "error" : ""}`}
    >
      <div className="tool-step-body">
        {hasDetails ? (
          <div ref={rowRef} className={`tool-step-sticky${sticky ? " is-open" : ""}`}>
            <button
              data-perf="chat.tool.toggle" className="tool-step-summary"
              type="button"
              aria-expanded={open}
              onPointerEnter={prefetch}
              onFocus={prefetch}
              onClick={() => { setMounted(true); toggle(); }}
            >
              <ToolStepSummary
                block={block}
                description={description}
                stateLabel={stateLabel}
                quietState={quietState}
                expandable
                open={open}
                matches={matches}
              />
            </button>
          </div>
        ) : (
          <div className="tool-step-summary tool-step-summary-static">
            <ToolStepSummary
              block={block}
              description={description}
              stateLabel={stateLabel}
              expandable={false}
              open={false}
            />
          </div>
        )}
        {hasDetails ? (
          <Disclosure open={open}>
            {showDetails ? <ToolDetailSurface block={block} open={showDetails} onCopyDetail={onCopyDetail}
              omit={description.repeats} named /> : null}
          </Disclosure>
        ) : null}
      </div>
    </div>
  );
});

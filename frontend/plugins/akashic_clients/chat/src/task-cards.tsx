import type { TimelineMessage } from "./message-timeline";
import { flowItemFindText, type FlowItem, type TaskFlowMember } from "./message-flow";
import type { ToolBlock } from "./chat-message";
import type { ToolSummaryFacts, ToolTaskSummary } from "@akashic/chat-ui-v1";
import { pluginToolSummary } from "./plugin-ui-runtime";
import { readToolData, toolDataText } from "@/message-rendering-policy";
import { Disclosure, formatToolDuration, useStickyDisclosure } from "./tool-result-view";
import { ToolDetailSurface, firstLine, toolDetailFindText, toolHasDetails } from "./tool-details";
import { AlertCircle, Bot, Check, ChevronDown } from "lucide-react";
import { memo, type PointerEvent as ReactPointerEvent, useCallback, useEffect, useId, useLayoutEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { chatPortalRoot } from "./chat-layout";
import { FindRegionCount, useFindRegion } from "./thread-find";

type TaskBatchItem = { kind: "task-batch"; key: string; origin: TimelineMessage; members: TaskFlowMember[] };
type RenderFlowItem = FlowItem | TaskBatchItem;

/** 连续 2 个及以上的委派任务收成一组；单个任务仍是普通流项，照常参与"更早步骤"折叠。 */
export function groupTaskBatches(flow: FlowItem[], version: number): RenderFlowItem[] {
  const result: RenderFlowItem[] = [];
  let batch: TaskFlowMember[] = [];
  const flush = () => {
    if (batch.length >= 2) {
      result.push({ kind: "task-batch", key: `task-batch-${batch[0].item.key}`, origin: batch[0].item.origin, members: batch });
    } else {
      result.push(...batch.map(({ item }) => item));
    }
    batch = [];
  };
  for (const item of flow) {
    const task = item.kind === "tool" ? toolTaskSummary(item.block, version) : null;
    if (item.kind === "tool" && task) {
      batch.push({ item, task });
    } else {
      flush();
      result.push(item);
    }
  }
  flush();
  return result;
}

const SUMMARY_STATUS: Record<ToolBlock["status"], ToolSummaryFacts["status"]> = {
  "input-available": "running",
  "output-available": "done",
  "output-error": "error",
  "output-unknown": "unknown",
};

// 同一次调用只在状态、结果或插件目录变化时重新询问 owner；参数对象来自消息，渲染之间保持同一引用。
const taskSummaryCache = new WeakMap<object, { status: ToolBlock["status"]; raw: unknown; version: number; task: ToolTaskSummary | null }>();

/** 工具 owner 把这次调用描述成委派任务时返回摘要；其他调用（含没有 owner 的归档调用）返回 null。 */
export function toolTaskSummary(block: ToolBlock, version: number): ToolTaskSummary | null {
  if (block.taskSummary) return block.taskSummary;
  if (!block.owner || typeof block.input !== "object" || block.input === null) return null;
  const raw = block.output === undefined ? block.errorText : block.output;
  const hit = taskSummaryCache.get(block.input);
  if (hit && hit.status === block.status && hit.raw === raw && hit.version === version) return hit.task;
  const task = pluginToolSummary({
    name: block.name, arguments: block.input, status: SUMMARY_STATUS[block.status], value: readToolData(raw),
  }, block.owner);
  taskSummaryCache.set(block.input, { status: block.status, raw, version, task });
  return task;
}

type TaskTone = "live" | "done" | "error" | "idle";

interface TaskView {
  title: string;
  tags: readonly string[];
  detail: string;
  cwd: string;
  preview: string;
  tone: TaskTone;
  stateLabel: string;
}

// 插件只给文字；状态缺省按调用回执，预览缺省取结果首行。
function taskView(block: ToolBlock, task: ToolTaskSummary): TaskView {
  const tone: TaskTone = task.state?.tone ?? (block.status === "input-available" ? "live"
    : block.status === "output-error" ? "error"
    : block.status === "output-available" ? "done"
    : "idle");
  const stateLabel = task.state?.label ?? (block.status === "input-available" ? "运行中"
    : block.status === "output-error" ? "失败"
    : block.status === "output-available" ? (block.durationMs !== undefined ? formatToolDuration(block.durationMs) : "完成")
    : "状态未知");
  // 插件给了预览就不再读结果：长结果在流式期间每帧都会重新渲染。
  const preview = task.preview?.trim() || (block.status === "input-available" ? "正在执行…"
    : firstLine(toolDataText(block.output === undefined ? block.errorText : block.output))
      || (block.status === "output-error" ? "执行失败" : ""));
  return {
    title: task.title.trim(),
    tags: task.tags ?? [],
    detail: task.detail?.trim() ?? "",
    cwd: task.cwd?.trim() ?? "",
    preview: preview.slice(0, 140),
    tone,
    stateLabel,
  };
}

function TaskGlyph({ tone }: { tone: TaskTone }) {
  return (
    <span className={`delegated-glyph is-${tone}`} aria-hidden="true">
      {tone === "error" ? <AlertCircle size={12} /> : tone === "done" ? <Check size={12} /> : <Bot size={12} />}
    </span>
  );
}

// 同一时刻只留一张浮卡：鼠标停在一行、键盘焦点在另一行时，后出现的替换先出现的。
let activeHoverCard: ((anchor: DOMRect | null) => void) | null = null;
const HOVER_OPEN_MS = 280;
const HOVER_CLOSE_MS = 120;

// 悬停或键盘聚焦一段时间后浮出详情；指针可以移进浮卡，Esc、滚动、缩放窗口与离开都会收起。
function useTaskHoverCard() {
  const [anchor, setAnchor] = useState<DOMRect | null>(null);
  const timer = useRef<number | null>(null);
  const cancel = useCallback(() => {
    if (timer.current !== null) window.clearTimeout(timer.current);
    timer.current = null;
  }, []);
  const hide = useCallback(() => {
    cancel();
    if (activeHoverCard === setAnchor) activeHoverCard = null;
    setAnchor(null);
  }, [cancel]);
  const show = useCallback((el: HTMLElement) => {
    cancel();
    timer.current = window.setTimeout(() => {
      timer.current = null;
      if (!el.isConnected) return;
      if (activeHoverCard !== setAnchor) activeHoverCard?.(null);
      activeHoverCard = setAnchor;
      // 1. 在出现的这一刻量锚点：等待期间的滚动或布局变化不留下过期坐标
      setAnchor(el.getBoundingClientRect());
    }, HOVER_OPEN_MS);
  }, [cancel]);
  const leave = useCallback(() => {
    cancel();
    timer.current = window.setTimeout(hide, HOVER_CLOSE_MS);
  }, [cancel, hide]);
  useEffect(() => hide, [hide]);
  useEffect(() => {
    if (!anchor) return;
    const onKeyDown = (event: KeyboardEvent) => { if (event.key === "Escape") hide(); };
    window.addEventListener("scroll", hide, true);
    window.addEventListener("resize", hide);
    document.addEventListener("keydown", onKeyDown, true);
    return () => {
      window.removeEventListener("scroll", hide, true);
      window.removeEventListener("resize", hide);
      document.removeEventListener("keydown", onKeyDown, true);
    };
  }, [anchor, hide]);
  return { anchor, show, hide, leave, cancel };
}

function TaskHoverCard({ id, view, anchor, onPointerEnter, onPointerLeave }: {
  id: string;
  view: TaskView;
  anchor: DOMRect;
  onPointerEnter: () => void;
  onPointerLeave: () => void;
}) {
  const cardRef = useRef<HTMLDivElement | null>(null);
  const [pos, setPos] = useState<{ top: number; left: number } | null>(null);
  useLayoutEffect(() => {
    const el = cardRef.current;
    if (!el) return;
    // 1. 优先放在行上方；放不下时放到下方，并整体压回视口内
    const box = el.getBoundingClientRect();
    const edge = 8;
    const above = anchor.top - box.height - edge;
    const below = Math.min(window.innerHeight - box.height - edge, anchor.bottom + edge);
    const left = Math.min(Math.max(12, anchor.left + 16), Math.max(12, window.innerWidth - box.width - 12));
    setPos({ top: above >= edge ? above : Math.max(edge, below), left });
  }, [anchor]);
  return createPortal(
    <div ref={cardRef} id={id} className="delegated-hover-card" role="tooltip"
      onPointerEnter={onPointerEnter} onPointerLeave={onPointerLeave}
      style={pos ? { top: pos.top, left: pos.left } : { top: 0, left: 0, visibility: "hidden" }}>
      <div className="delegated-hover-card__head">
        <TaskGlyph tone={view.tone} />
        <span className="delegated-hover-card__title">{view.title}</span>
        <span className={`delegated-hover-card__status is-${view.tone}`}>{view.stateLabel}</span>
      </div>
      {view.detail || view.cwd || view.tags.length ? (
        <div className="delegated-hover-card__meta">
          {view.tags.map((tag) => <span key={tag} className="delegated-tag">{tag}</span>)}
          {view.detail ? <span>{view.detail}</span> : null}
          {view.cwd ? <code className="delegated-hover-card__cwd">{view.cwd}</code> : null}
        </div>
      ) : null}
      {view.preview ? <p className="delegated-hover-card__preview">{view.preview}</p> : null}
    </div>,
    chatPortalRoot(),
  );
}

function TaskRowContent({ view, open, expandable, matches }: { view: TaskView; open: boolean; expandable: boolean; matches: number }) {
  return (
    <span className="delegated-row-inner">
      <TaskGlyph tone={view.tone} />
      <span className="delegated-row-main">
        <span className="delegated-row-top">
          <span className="delegated-row-title">{view.title}</span>
          {view.tags.map((tag) => <span key={tag} className="delegated-tag">{tag}</span>)}
          {view.detail ? <span className="delegated-model">{view.detail}</span> : null}
        </span>
        {view.preview ? <span className={`delegated-row-preview is-${view.tone}`}>{view.preview}</span> : null}
      </span>
      <span className="delegated-row-meta">
        <FindRegionCount count={matches} />
        <span className={`delegated-state-label is-${view.tone}`}>{view.stateLabel}</span>
        {expandable ? <ChevronDown className={`tool-step-chevron ${open ? "open" : ""}`} size={14} aria-hidden="true" /> : null}
      </span>
    </span>
  );
}

export const TaskCard = memo(function TaskCard({ block, task, member = false, onCopyDetail }: {
  block: ToolBlock;
  task: ToolTaskSummary;
  member?: boolean;
  onCopyDetail?: (text: string) => void;
}) {
  const view = taskView(block, task);
  const hasDetails = toolHasDetails(block);
  const { open, sticky, rowRef, toggle, setOpen } = useStickyDisclosure(block.status === "output-error");
  const findText = useCallback(() => toolDetailFindText(block), [block]);
  const matches = useFindRegion(rowRef, open, findText, setOpen);
  const tooltipId = useId();
  const hover = useTaskHoverCard();
  // 展开后详情已经在眼前，不再浮出摘要。
  const hoverProps = {
    onPointerEnter: (event: ReactPointerEvent<HTMLElement>) => { if (event.pointerType === "mouse" && !open) hover.show(event.currentTarget); },
    onPointerLeave: hover.leave,
  };
  const settled = view.tone === "done" && !open;
  const content = <TaskRowContent view={view} open={open} expandable={hasDetails} matches={matches} />;
  return (
    <div className={`delegated-card${member ? " is-member" : " is-single"}${view.tone === "error" ? " is-error" : ""}${settled ? " is-settled" : ""}`}>
      {hasDetails ? (
        <div ref={rowRef} className={`tool-step-sticky${sticky ? " is-open" : ""}`}>
          <button type="button" data-perf="chat.tool.toggle" className="delegated-row-trigger" aria-expanded={open}
            aria-describedby={hover.anchor ? tooltipId : undefined} {...hoverProps}
            onFocus={(event) => { if (!open && event.currentTarget.matches(":focus-visible")) hover.show(event.currentTarget); }}
            onBlur={hover.hide}
            onClick={() => { hover.hide(); toggle(); }}>
            {content}
          </button>
        </div>
      ) : <div className="delegated-row-trigger is-static" {...hoverProps}>{content}</div>}
      {hover.anchor ? <TaskHoverCard id={tooltipId} view={view} anchor={hover.anchor}
        onPointerEnter={hover.cancel} onPointerLeave={hover.leave} /> : null}
      {hasDetails ? (
        <Disclosure open={open}>
          <ToolDetailSurface block={block} open={open || sticky} onCopyDetail={onCopyDetail} className="delegated-detail-surface" />
        </Disclosure>
      ) : null}
    </div>
  );
});

// 组头的计数按运行中、失败、完成、其他排列；运行中与完成用固定说法，失败与其他按卡片上的状态文字（如"已取消"）分别计数。
function taskBatchCounts(views: TaskView[]): { summary: string; live: number; failed: number } {
  const counts = new Map<string, number>();
  for (const tone of ["live", "error", "done", "idle"] as const) {
    for (const view of views.filter((item) => item.tone === tone)) {
      const label = tone === "live" ? "运行中" : tone === "done" ? "完成" : view.stateLabel;
      counts.set(label, (counts.get(label) ?? 0) + 1);
    }
  }
  return {
    summary: [...counts].map(([label, count]) => `${count} ${label}`).join(" · "),
    live: views.filter((view) => view.tone === "live").length,
    failed: views.filter((view) => view.tone === "error").length,
  };
}

export function TaskBatchCard({ members, onCopyToolDetail }: {
  members: TaskFlowMember[];
  onCopyToolDetail?: (text: string) => void;
}) {
  const views = members.map(({ item, task }) => taskView(item.block, task));
  const counts = taskBatchCounts(views);
  // 有任务在跑或失败时默认展开；之后的开合只由读者决定，状态变化不把组弹开或收起。
  const { open, sticky, rowRef, toggle, setOpen } = useStickyDisclosure(counts.live > 0 || counts.failed > 0);
  const [mounted, setMounted] = useState(open);
  const prefetch = () => setMounted(true);
  const findText = useCallback(() => members.map(({ item }) => flowItemFindText(item)).join("\n"), [members]);
  const matches = useFindRegion(rowRef, open, findText, (next) => { setMounted(true); setOpen(next); });
  const settled = counts.live === 0 && counts.failed === 0 && !open;
  return (
    <div className={`delegated-group${sticky ? " is-open" : ""}${counts.failed ? " has-error" : ""}${settled ? " is-settled" : ""}`}>
      <div ref={rowRef} className={`tool-step-sticky${sticky ? " is-open" : ""}`}>
        <button type="button" data-perf="chat.tool.toggle" className="delegated-group-summary" aria-expanded={open}
          onPointerEnter={prefetch} onFocus={prefetch} onClick={() => { setMounted(true); toggle(); }}>
          <span className="delegated-dot-stack" aria-hidden="true">
            {views.slice(0, 3).map((view, index) => <span key={members[index].item.key} className={`delegated-dot is-${view.tone}`} />)}
            {members.length > 3 ? <span className="delegated-dot-more">+{members.length - 3}</span> : null}
          </span>
          <span className="delegated-group-title">{members.length} 个委派任务</span>
          <span className={`delegated-group-counts${counts.live ? " is-live" : counts.failed ? " is-error" : ""}`}>{counts.summary}</span>
          <span className="delegated-group-right">
            <FindRegionCount count={matches} />
            <ChevronDown className={`tool-group-caret ${open ? "open" : ""}`} size={14} aria-hidden="true" />
          </span>
        </button>
      </div>
      <Disclosure open={open}>
        {mounted ? (
          <div className="delegated-group-members">
            {members.map(({ item, task }) => (
              <TaskCard key={item.key} block={item.block} task={task} member onCopyDetail={onCopyToolDetail} />
            ))}
          </div>
        ) : null}
      </Disclosure>
    </div>
  );
}

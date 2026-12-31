import { Suspense, lazy, memo, type ComponentType, useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import type { MessageResponseProps } from "@/components/ai-elements/message-response";
import { StaticMessageResponse, richRendererFallback } from "./static-message-response";
import { detectMessageRenderingFeatures, messageNeedsMarkdown } from "@/message-rendering-policy";
import { usePacedText } from "./stream-pace";
import type { ModelAttempt } from "./message-timeline";
import { Disclosure, useStickyDisclosure } from "./tool-result-view";
import { Reasoning, ReasoningTrigger, useReasoning } from "@/components/ai-elements/reasoning";
import { FindRegionCount, useFindRegion } from "./thread-find";
import { Brain, ChevronDown } from "lucide-react";

const LazyMessageResponse = lazy<ComponentType<MessageResponseProps>>(() =>
  import("@/components/ai-elements/message-response").then(({ MessageResponse }) => ({ default: MessageResponse }), richRendererFallback),
);

// 富文本渲染器是懒加载分块(950KB / 307KB gzip):首个含代码或数学的消息出现时才取,
// 慢链路上打开或切入富会话要在关键路径上付这笔传输与求值。挂载后空闲预热一次;
// 省流模式不预热；其他会话会在空闲时下载这份分块。
export function warmMessageRenderer(): void {
  const connection = (navigator as { connection?: { saveData?: boolean } }).connection;
  if (connection?.saveData) return;
  void import("@/components/ai-elements/message-response").catch((error: unknown) => {
    console.warn("Message renderer preload failed; rendering will report any loading failure.", error);
  });
}

export const MessageBody = memo(function MessageBody({
  content,
  streaming,
  paced = false,
  deferRichContent,
  onError,
}: {
  content: string;
  streaming: boolean;
  /** 外层已按节奏放字：渲染器只做贴身的淡入，不再叠一层延迟。 */
  paced?: boolean;
  deferRichContent: boolean;
  onError?: (error: unknown) => void;
}) {
  if (!messageNeedsMarkdown(content)) {
    return <p className="plain-message-response">{content}</p>;
  }
  const features = detectMessageRenderingFeatures(content);
  // 打开历史会话时富文本分块可能还在下载：先用主包里的静态渲染排好标题、列表与代码块，不把 ##、``` 原文露给读者。
  // 含公式的仍放原文（静态渲染不保护公式，$a*b*c$ 会被当成强调改写）；流式也放原文（出字前已预热分块，
  // 静态的流式分段按空行切，会把围栏里的空行后半段切出代码块）。
  const fallback = streaming || features.math
    ? <p className="plain-message-response">{content}</p>
    : <StaticMessageResponse onError={onError}>{content}</StaticMessageResponse>;
  if (deferRichContent) {
    if (features.math || features.code) {
      return (
        <Suspense fallback={fallback}>
          <LazyMessageResponse isAnimating={streaming} paced={paced}>{content}</LazyMessageResponse>
        </Suspense>
      );
    }
    return <StaticMessageResponse streaming={streaming} onError={onError}>{content}</StaticMessageResponse>;
  }
  return (
    <Suspense fallback={fallback}>
      <LazyMessageResponse isAnimating={streaming} paced={paced}>{content}</LazyMessageResponse>
    </Suspense>
  );
});

/** 正文出字前先把富文本渲染器加载好：否则首段先以纯文本占位显示，渲染器就绪后又从头重打一遍。 */
export function RichMarkdownWarmup() {
  return <div hidden><Suspense fallback={null}><LazyMessageResponse>{""}</LazyMessageResponse></Suspense></div>;
}

/** 草稿正文按到达节奏放字，结束时由 usePacedText 一次刷出剩余。 */
export function PacedMessageBody({ turnId, content, streaming, onError }: { turnId?: string; content: string; streaming: boolean; onError?: (error: unknown) => void }) {
  const paced = usePacedText(content, streaming, turnId);
  return <MessageBody content={paced} streaming={streaming} paced deferRichContent onError={onError} />;
}

/** 重试与压缩进度共用一张状态卡：首行是状态，其余是原始原因，停止就在旁边。 */
export function RetryStatus({ text, attempt, onStop }: { text: string; attempt?: ModelAttempt | null; onStop?: () => void }) {
  const [serverHeadline, ...detail] = text.split("\n");
  const now = useClock(attempt ? 1000 : null);
  // 退避等待按服务端允许时间自己倒数，断线重连后也不显示过期的秒数。
  const remaining = attempt?.next_attempt_at ? Math.max(0, Math.ceil(attempt.next_attempt_at - now / 1000)) : null;
  const headline = attempt && remaining !== null
    ? `模型暂时不可用，${remaining ? `约 ${remaining} 秒后` : "即将"}进行第 ${attemptLabel(attempt)} 次尝试`
    : serverHeadline;
  return <div className="retry-status" role="status">
    <div className="retry-status__text">
      <strong>{headline}</strong>
      {attempt ? <span>{elapsedLabel(now / 1000 - attempt.failing_since)} · 上次：{attempt.last_failure}</span> : null}
      {detail.length ? <code>{detail.join("\n")}</code> : null}
    </div>
    {onStop ? <button type="button" onClick={onStop}>停止</button> : null}
  </div>;
}

/** 重试中的尝试：草稿上方一行小字，持续到这次尝试结束；原始错误折叠起来。 */
export function AttemptStatus({ attempt, onStop }: { attempt: ModelAttempt; onStop?: () => void }) {
  const [open, setOpen] = useState(false);
  const now = useClock(15000);
  const summary = `上游不稳定 · 第 ${attemptLabel(attempt)} 次尝试 · ${elapsedLabel(now / 1000 - attempt.failing_since)} · 上次：${attempt.last_failure}`;
  return <div className="attempt-status" role="status">
    <div className="attempt-status__details">
      {attempt.detail ? <>
        <button type="button" className="attempt-status__trigger" aria-expanded={open} onClick={() => setOpen((value) => !value)}>{summary}</button>
        <Disclosure open={open}><code>{attempt.detail}</code></Disclosure>
      </> : <span>{summary}</span>}
    </div>
    {onStop ? <button type="button" onClick={onStop}>停止</button> : null}
  </div>;
}

function attemptLabel(attempt: ModelAttempt): string {
  return attempt.limit === null ? String(attempt.attempt) : `${attempt.attempt}/${attempt.limit}`;
}

// 面向用户的持续时长只精确到分钟，避免每秒改写状态文字。
function elapsedLabel(seconds: number): string {
  const minutes = Math.floor(Math.max(0, seconds) / 60);
  if (minutes < 1) return "已持续不到 1 分钟";
  if (minutes < 60) return `已持续 ${minutes} 分钟`;
  return `已持续 ${Math.floor(minutes / 60)} 小时${minutes % 60 ? ` ${minutes % 60} 分钟` : ""}`;
}

// 按给定间隔刷新的当前时间；间隔为 null 时不挂定时器。
function useClock(intervalMs: number | null): number {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    if (intervalMs === null) return;
    const timer = window.setInterval(() => setNow(Date.now()), intervalMs);
    return () => window.clearInterval(timer);
  }, [intervalMs]);
  return now;
}

export const ThinkingRow = memo(function ThinkingRow({
  content,
  streaming,
  duration,
}: {
  content: string;
  streaming: boolean;
  duration?: number;
}) {
  const { open, sticky, rowRef, setOpen } = useStickyDisclosure(false);
  const [mounted, setMounted] = useState(false);
  const prefetch = () => setMounted(true);
  const features = streaming ? null : detectMessageRenderingFeatures(content);
  const needsRichContent = streaming || features?.math || features?.code;
  const setFindOpen = useCallback((next: boolean) => {
    setMounted(true);
    setOpen(next);
  }, [setOpen]);
  return (
    // 流式时只在标题行滚动最新一句，不自动展开：展开会与标题行重复同一句，结束时行重挂载又会瞬间收起。
    // Render ordinary Markdown right away; math and code still need the rich renderer.
    // defaultOpen={false} 不能省：Reasoning 只凭它判断“显式关闭”，省了流式时会在渲染期自动展开。
    <Reasoning className="thinking-row" isStreaming={streaming} defaultOpen={false} open={open}
      onOpenChange={(next) => { setMounted(true); setOpen(next); }}
      data-sticky={sticky ? "true" : undefined} duration={duration}>
      <ThinkingRowTrigger content={streaming ? content : ""} findText={content} rowRef={rowRef}
        onPrefetch={prefetch} onFindOpen={setFindOpen} />
      <Disclosure open={open}>
        {mounted ? <div className="process-content" data-state={open ? "open" : "closed"}>
          <div className="process-text process-markdown">
            {needsRichContent ? <Suspense fallback={<span className="process-markdown-fallback">{content}</span>}>
              <LazyMessageResponse isAnimating={streaming}>{content}</LazyMessageResponse>
            </Suspense> : <StaticMessageResponse>{content}</StaticMessageResponse>}
          </div>
        </div> : null}
      </Disclosure>
    </Reasoning>
  );
});

function ThinkingRowTrigger({ content, findText, rowRef, onPrefetch, onFindOpen }: {
  content: string;
  findText: string;
  rowRef: React.RefObject<HTMLDivElement | null>;
  onPrefetch: () => void;
  onFindOpen: (open: boolean) => void;
}) {
  const { isOpen, isStreaming, duration } = useReasoning();
  const text = useCallback(() => findText, [findText]);
  const matches = useFindRegion(rowRef, isOpen, text, onFindOpen);
  return (
    <div ref={rowRef} className="process-trigger-sticky">
      <ReasoningTrigger className={`process-trigger ${isStreaming ? "is-streaming" : ""}`}
        onPointerEnter={onPrefetch} onFocus={onPrefetch}>
        <Brain className="process-trigger-icon" size={14} aria-hidden="true" />
        <span className="process-trigger-label">
          {isStreaming ? "正在思考" : duration ? `已思考 ${duration}s` : "已思考"}
        </span>
        {content ? <ThinkingTail content={content} /> : null}
        <FindRegionCount count={matches} />
        <ChevronDown className={`process-chevron ${isOpen ? "open" : ""}`} size={14} aria-hidden="true" />
      </ReasoningTrigger>
    </div>
  );
}

/** 流式思考只显示最新一行的末尾：长行写满一屏后仍能看到它在往前走，换行时接着从新行开始。 */
function ThinkingTail({ content }: { content: string }) {
  const paced = usePacedText(content, true);
  const line = latestLine(paced);
  const frame = useRef<HTMLSpanElement>(null);
  // 必要 effect：只有排版后才知道这一行是否超出槽位，超出时左缘淡出、右端贴齐最新文字。
  useLayoutEffect(() => {
    const element = frame.current;
    const text = element?.firstElementChild;
    if (!element || !text) return;
    // 内层是不可收缩的单行 flex 项。直接消费布局结果，放字、字体和槽宽变化都不必同步强排。
    let available = 0;
    let used = 0;
    const observer = new ResizeObserver((entries) => {
      for (const entry of entries) {
        if (entry.target === element) available = Math.round(entry.contentRect.width);
        else used = Math.round(entry.contentRect.width);
      }
      element.classList.toggle("is-clipped", used > available);
    });
    observer.observe(element);
    observer.observe(text);
    return () => observer.disconnect();
  }, []);
  return <span ref={frame} className="process-trigger-summary is-tail"><span>{line}</span></span>;
}

// 从末尾往前找最后一个非空行，避免每帧把整段思考切成行数组。
function latestLine(text: string): string {
  let end = text.length;
  while (end > 0) {
    const start = text.lastIndexOf("\n", end - 1) + 1;
    const line = text.slice(start, end).trim();
    if (line) return line;
    end = start - 1;
  }
  return "";
}

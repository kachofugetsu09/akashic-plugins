import { startTransition, useCallback, useLayoutEffect, useRef, useState, useSyncExternalStore, type ReactNode, type RefObject } from "react";
import { flushSync } from "react-dom";
import { userInput, type TimelineMessage } from "./message-timeline";
import { chatLayout, subscribeChatLayout } from "./chat-layout";
import { useMessageSelectionActive } from "./message-selection";

const reveal = new WeakMap<Element, () => void>();

/** 引用、目录或阅读位置可以跨过预读区直接命中。先挂上正文，再量位置或展开过程。 */
export function showHistoryMessage(anchor: HTMLElement) {
  const show = reveal.get(anchor);
  if (show) flushSync(show);
}

const ESTIMATED_HEIGHT = 160;

function historyBufferRows() {
  // 窄阅读列换行多。保留 3000px 近区，限制切会话后继续挂载的屏外正文，给首次点按留出主线程。
  const { narrow, compact } = chatLayout();
  return narrow ? 30 : compact ? 96 : 160;
}

/** 一列共用两个观察器。滚动时优先附近的消息，停下来后再逐帧排版缓冲区。 */
export function useHistoryRows() {
  const bufferRows = useSyncExternalStore(subscribeChatLayout, historyBufferRows);
  const [watch] = useState(() => {
    const rows = new Map<Element, (height: number | null) => void>();
    const waiting = new Set<Element>();
    let near: IntersectionObserver;
    let buffer: IntersectionObserver;
    let frame = 0;
    let resume = 0;

    const fill = () => {
      frame = 0;
      startTransition(() => {
        let count = 0;
        for (const row of waiting) {
          waiting.delete(row);
          reveal.get(row)?.();
          if (++count === 6) break;
        }
      });
      schedule();
    };
    const schedule = () => {
      if (!frame && !resume && waiting.size) frame = requestAnimationFrame(fill);
    };
    const onScroll = () => {
      cancelAnimationFrame(frame);
      frame = 0;
      clearTimeout(resume);
      resume = window.setTimeout(() => { resume = 0; schedule(); }, 100);
    };
    // 1. 直接跳到旧消息时也能在阅读区外提前接上，优先于后台排版。
    const approach = (entries: IntersectionObserverEntry[]) => {
      for (const { target, isIntersecting } of entries) {
        if (!isIntersecting) continue;
        waiting.delete(target);
        rows.get(target)?.(null);
      }
    };
    // 2. 离开缓冲区时保留实际高度、展开状态、焦点及选区。
    const bufferChanged = (entries: IntersectionObserverEntry[]) => {
      for (const { target, isIntersecting, boundingClientRect } of entries) {
        if (isIntersecting) {
          if (reveal.has(target)) waiting.add(target);
        } else {
          waiting.delete(target);
          if (reveal.has(target) || target.matches(":focus-within") || target.querySelector('[aria-expanded="true"], details[open], video, audio')
            || document.getSelection()?.containsNode(target, true)) continue;
          rows.get(target)?.(boundingClientRect.height);
        }
      }
      schedule();
    };

    return (row: HTMLDivElement, setHeight: (height: number | null) => void, distance: number) => {
      const root = row.closest(".conversation-scroll");
      if (!root) return;
      if (!rows.size) {
        near = new IntersectionObserver(approach, { root, rootMargin: "3000px 0px" });
        buffer = new IntersectionObserver(bufferChanged, { root, rootMargin: `${distance}px 0px` });
        root.addEventListener("scroll", onScroll, { passive: true });
      }
      rows.set(row, setHeight);
      buffer.observe(row);
      near.observe(row);
      return () => {
        buffer.unobserve(row);
        near.unobserve(row);
        waiting.delete(row);
        rows.delete(row);
        if (rows.size) return;
        root.removeEventListener("scroll", onScroll);
        clearTimeout(resume);
        cancelAnimationFrame(frame);
        resume = frame = 0;
      };
    };
  });
  return useCallback((row: HTMLDivElement, setHeight: (height: number | null) => void) =>
    watch(row, setHeight, bufferRows * ESTIMATED_HEIGHT), [watch, bufferRows]);
}

/** 保留消息顺序和锚点，只有阅读区附近的消息需要创建 Markdown、工具面板和插件。 */
export function HistoryRow({ watch, message, partOnly, eager, isolated, copied, messageElementsRef, children }: {
  watch: ReturnType<typeof useHistoryRows>;
  message: TimelineMessage;
  partOnly: boolean;
  eager: boolean;
  isolated: boolean;
  copied: boolean;
  messageElementsRef: RefObject<Map<string, HTMLDivElement>>;
  children: () => ReactNode;
}) {
  const anchor = useRef<HTMLDivElement>(null);
  const bind = useCallback((element: HTMLDivElement | null) => {
    anchor.current = element;
    if (element) messageElementsRef.current.set(message.id, element);
    else messageElementsRef.current.delete(message.id);
  }, [message.id, messageElementsRef]);
  const selecting = useMessageSelectionActive();
  const [height, setHeight] = useState<number | null>(eager ? null : ESTIMATED_HEIGHT);
  const placeholder = eager || selecting ? null : height;
  const mounted = placeholder === null;
  useLayoutEffect(() => {
    const row = anchor.current;
    if (eager || selecting || !row) return;
    return watch(row, setHeight);
  }, [eager, selecting, watch]);
  useLayoutEffect(() => {
    const row = anchor.current;
    if (mounted || !row) return;
    reveal.set(row, () => setHeight(null));
    return () => { reveal.delete(row); };
  }, [mounted]);

  return <div ref={bind}
    className={`web-message-anchor${isolated ? " history-isolated" : ""} timeline-${message.body.kind}${partOnly ? " is-part-only" : ""}`}
    tabIndex={-1} data-message-id={message.id} data-message-kind={message.body.kind} data-message-seq={message.seq}
    data-user-input={userInput(message) || undefined} data-copied={copied || undefined}
    style={mounted ? undefined : { height: placeholder }}>
    {mounted ? children() : null}
  </div>;
}

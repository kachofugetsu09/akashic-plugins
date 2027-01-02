import { observeReply } from "./usage-telemetry";
import { startTransition, useCallback, useEffect, useLayoutEffect, useRef, useState, type ReactNode, type RefObject } from "react";
import { flushSync } from "react-dom";
import { userInput, type TimelineMessage } from "./message-timeline";
import { useMessageSelectionActive } from "./message-selection";

const reveal = new WeakMap<Element, () => void>();

/** 引用、目录或阅读位置可以跨过预读区直接命中。先挂上正文，再量位置或展开过程。 */
export function showHistoryMessage(anchor: HTMLElement) {
  const show = reveal.get(anchor);
  if (show) flushSync(show);
}

// 尾页回复一直挂载，但长代码的高亮树可能离视口几十屏远。离屏后用实际高度
// 隔离，浏览器会提前恢复附近的布局。独立于分页缓冲区，分栏跨断点不重置。
function watchCompletedReply(row: HTMLElement) {
  const reset = () => {
    row.style.contentVisibility = "";
    row.style.containIntrinsicBlockSize = "";
  };
  // 观察期间始终监听正文替换。旧的交叉记录可能在 Markdown 挂载之前就已入队，
  // 先清空它们，再从下一次自然布局取高，不能用旧占位把新正文封住。
  let measured: DOMRectReadOnly | undefined;
  const visibility = new IntersectionObserver(entries => {
    const { isIntersecting, boundingClientRect: box } = entries[entries.length - 1];
    // auto already paints intersecting rows. Clearing containment as a row
    // crosses the viewport invalidates the highlighted subtree before scroll.
    if (isIntersecting || !box.height) return;
    measured = box;
    row.style.containIntrinsicBlockSize = `auto ${box.height}px`;
    row.style.contentVisibility = "auto";
  });
  // 改宽后距视口很远的行只保留滚动占位，进入预读区就按新宽度排版。
  // 不在分隔条每次移动时同步唤醒所有远区的高亮树。
  const approach = new IntersectionObserver(([entry]) => {
    if (entry.isIntersecting) refresh();
  }, { root: row.closest(".conversation-scroll"), rootMargin: "3000px 0px" });
  const refresh = () => {
    approach.disconnect();
    measured = undefined;
    visibility.takeRecords();
    visibility.unobserve(row);
    reset();
    visibility.observe(row);
  };
  const changes = new MutationObserver(refresh);
  changes.observe(row, { childList: true, subtree: true, characterData: true });
  // 跳过渲染时子树没有尺寸通知，加载、字体与原生折叠也要能唤醒它。
  const events = new AbortController();
  const options = { capture: true, signal: events.signal };
  for (const name of ["load", "error", "toggle"]) row.addEventListener(name, refresh, options);
  document.fonts.addEventListener("loadingdone", refresh, options);
  let frame = 0;
  const sizes = new ResizeObserver(([entry]) => {
    if (!measured) return;
    const { inlineSize, blockSize } = entry.borderBoxSize[0];
    if (blockSize === measured.height) {
      if (inlineSize !== measured.width) {
        measured = undefined;
        approach.observe(row);
      }
      return;
    }
    // 避开当前轮 ResizeObserver 的读写循环。
    cancelAnimationFrame(frame);
    frame = requestAnimationFrame(refresh);
  });
  sizes.observe(row, { box: "border-box" });
  visibility.observe(row);
  return () => {
    events.abort();
    cancelAnimationFrame(frame);
    approach.disconnect();
    sizes.disconnect();
    changes.disconnect();
    visibility.disconnect();
    reset();
  };
}

const ESTIMATED_HEIGHT = 160;

/** 两侧各预读一屏。只观察实际滚动区，不按消息条数猜测屏外高度。 */
export function useHistoryRows() {
  const [watch] = useState(() => {
    const rows = new Map<Element, (height: number | null) => void>();
    let observer: IntersectionObserver;
    return (row: HTMLDivElement, setHeight: (height: number | null) => void) => {
      if (!rows.size) {
        const root = row.closest(".conversation-scroll");
        if (!root) return;
        observer = new IntersectionObserver(entries => startTransition(() => {
          for (const { target, isIntersecting, boundingClientRect: box } of entries) {
            // 空间隐藏时高度为零，不能覆盖滚动占位。
            if (isIntersecting) rows.get(target)?.(null);
            else if (box.width && !reveal.has(target) && !target.matches(":focus-within")
              && !target.querySelector('[aria-expanded="true"], details[open], video, audio')
              && !document.getSelection()?.containsNode(target, true)) rows.get(target)?.(box.height);
          }
        }), { root, rootMargin: "100% 0px" });
      }
      rows.set(row, setHeight);
      observer.observe(row);
      return () => {
        observer.unobserve(row);
        rows.delete(row);
        if (!rows.size) observer.disconnect();
      };
    };
  });
  return watch;
}

/** 保留消息顺序和锚点，只有阅读区附近的消息需要创建 Markdown、工具面板和插件。 */
export function HistoryRow({ watch, message, partOnly, eager, isolated, historical, trackView, copied, messageElementsRef, children }: {
  watch: ReturnType<typeof useHistoryRows>;
  message: TimelineMessage;
  partOnly: boolean;
  eager: boolean;
  isolated: boolean;
  historical: boolean;
  trackView: boolean;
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
  const completed = historical && message.body.kind === "output" && message.body.finish === "complete";
  const placeholder = eager || selecting ? null : height;
  const mounted = placeholder === null;
  useEffect(() => {
    if (!mounted || !trackView || !anchor.current) return;
    return observeReply(anchor.current, message);
  }, [mounted, trackView, message]);
  useLayoutEffect(() => {
    const row = anchor.current;
    if (!row || !completed || isolated || selecting) return;
    return watchCompletedReply(row);
  }, [completed, isolated, selecting]);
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
    data-history-reply={completed || undefined}
    data-user-input={userInput(message) || undefined} data-copied={copied || undefined}
    style={mounted ? undefined : { height: placeholder }}>
    {mounted ? children() : null}
  </div>;
}

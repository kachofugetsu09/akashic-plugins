import { useStickToBottomContext } from "use-stick-to-bottom";
import { PureComponent, useCallback, useEffect, useLayoutEffect, useRef, useState, type RefObject } from "react";
import { chatLayout } from "./chat-layout";
import { type TimelineMessage, userInput } from "./message-timeline";
import { holdTurnRoom, readingPosition } from "./desktop-auto-scroll";

type PinProps = { edgeId?: string; scrollRef: RefObject<HTMLElement | null> };

/** 补页可能跨多帧渲染。只在 React 真正改动 DOM 的前后各量一次，保留期间用户滚过的距离。 */
class HistoryPin extends PureComponent<PinProps> {
  getSnapshotBeforeUpdate(previous: PinProps) {
    const scroller = this.props.scrollRef.current;
    if (!scroller || previous.edgeId === this.props.edgeId) return null;
    const position = readingPosition(scroller);
    if (position) return position;
    // 停在最上方时，阅读线可能落在加载按钮或日期分隔上。
    const first = scroller.querySelector<HTMLElement>(".web-message-anchor[data-message-id]");
    return first ? { id: first.dataset.messageId!, offset: first.getBoundingClientRect().top - scroller.getBoundingClientRect().top } : null;
  }

  componentDidUpdate(_: PinProps, _state: unknown, position: ReturnType<typeof readingPosition>) {
    const scroller = this.props.scrollRef.current;
    if (!scroller || !position) return;
    const anchor = scroller.querySelector<HTMLElement>(`.web-message-anchor[data-message-id="${CSS.escape(position.id)}"]`);
    if (!anchor) return;
    // 短回答靠底部留白停在提问开头。补页后若仍是旧高度，浏览器会夹短下面的补偿。
    const content = scroller.querySelector<HTMLElement>(".conversation-content");
    if (content?.style.minHeight) holdTurnRoom(scroller, content);
    const delta = anchor.getBoundingClientRect().top - scroller.getBoundingClientRect().top - position.offset;
    if (Math.abs(delta) > 1) scroller.scrollTop += delta;
  }

  render() { return null; }
}

/** 两端共用预读规则。折叠步骤不一定撑高页面，每次边界前进后都重新判断是否仍在预读区。 */
export function HistoryBoundary({ direction, edgeId, hasMore, loading, preload, onLoad }: {
  preload?: TimelineMessage[];
  direction: "older" | "newer";
  edgeId: string | undefined;
  hasMore: boolean;
  loading: boolean;
  onLoad: (preloadSize?: number) => Promise<void>;
}) {
  const older = direction === "older";
  const { scrollRef } = useStickToBottomContext();
  const rowRef = useRef<HTMLDivElement>(null);
  const latest = useRef({ onLoad, loading });
  useLayoutEffect(() => { latest.current = { onLoad, loading }; }, [onLoad, loading]);
  const busy = useRef<string | null>(null);
  const [failure, setFailure] = useState<{ id: string; reason: string } | null>(null);
  const failed = failure && failure.id === edgeId;

  const load = useCallback(async (preloadSize?: number) => {
    if (!edgeId || busy.current === edgeId || latest.current.loading) return;
    busy.current = edgeId;
    setFailure(null);
    try {
      await latest.current.onLoad(preloadSize);
    } catch (error) {
      if (error instanceof DOMException && error.name === "AbortError") return;
      setFailure({ id: edgeId, reason: error instanceof Error ? error.message : String(error) });
    } finally {
      if (busy.current === edgeId) busy.current = null;
    }
  }, [edgeId]);

  useEffect(() => {
    const row = rowRef.current;
    const root = scrollRef.current;
    if (failed || loading || !hasMore || !row || !root || typeof IntersectionObserver === "undefined") return;
    // 快速连续上翻时提前接下一页。短会话不让预读区覆盖整列，查找窗口只在接近边界时补页。
    const distance = older && preload ? Math.min(root.scrollHeight / 2, root.clientHeight * 16) : root.clientHeight * 0.8;
    const margin = Math.max(240, Math.round(distance));
    const observer = new IntersectionObserver((entries) => {
      if (entries.some((entry) => entry.isIntersecting)) void load();
    }, { root, rootMargin: older ? `${margin}px 0px 0px` : `0px 0px ${margin}px` });
    observer.observe(row);
    return () => observer.disconnect();
  }, [failed, hasMore, load, loading, older, preload, scrollRef]);

  useEffect(() => {
    // 按近期每轮的行数估算还要读多少。最后一页照常对齐到提问。
    const scroller = scrollRef.current;
    if (!scroller || !preload || loading || !hasMore || failed) return;
    const compact = chatLayout().compact;
    const turns = preload.filter(userInput).length;
    const connection = (navigator as { connection?: { saveData?: boolean } }).connection;
    const remaining = (compact ? 64 : 128) - turns;
    const room = (compact ? 1920 : 3072) - preload.length;
    if (!turns || connection?.saveData) return;
    const size = Math.min(200, room, Math.ceil(remaining * preload.length / turns));
    // 一页已经接近目标时不再为最后几条单独发请求。
    if (size < 12) return;
    let timer = 0;
    const schedule = () => {
      window.clearTimeout(timer);
      if (!document.hidden) timer = window.setTimeout(() => void load(size), 200);
    };
    schedule();
    scroller.addEventListener("scroll", schedule, { passive: true });
    document.addEventListener("visibilitychange", schedule);
    return () => {
      window.clearTimeout(timer);
      scroller.removeEventListener("scroll", schedule);
      document.removeEventListener("visibilitychange", schedule);
    };
  }, [preload, loading, hasMore, failed, load, scrollRef]);

  const pin = older ? <HistoryPin edgeId={edgeId} scrollRef={scrollRef} /> : null;
  if (!hasMore) return <>{pin}<p className="desktop-history-start">对话开头</p></>;
  const label = older ? "更早的消息" : "之后的消息";
  return <>{pin}<div ref={rowRef} className={older ? "desktop-history-loader" : "desktop-history-loader history-window-end"}
    data-loading={loading || undefined}>
    {loading ? <span role="status"><i className="desktop-history-loader__spinner" aria-hidden="true" />正在加载{label}</span>
      : failed ? <button type="button" title={failure.reason} onClick={() => void load()}>加载{label}失败，重试</button>
      : <button type="button" onClick={() => void load()}>{older ? "↑" : "↓"} {label}</button>}
  </div></>;
}

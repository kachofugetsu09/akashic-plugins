import { useStickToBottomContext } from "use-stick-to-bottom";
import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";

// 工具结果等隐藏行没有 DOM。只在补页期间跟踪第一个真实消息的位置。
function pinFirstMessage(scroller: HTMLElement) {
  const anchor = scroller.querySelector<HTMLElement>(".web-message-anchor[data-message-id]");
  const id = anchor?.dataset.messageId;
  return anchor && id ? { id, top: anchor.getBoundingClientRect().top - scroller.getBoundingClientRect().top } : null;
}

/** 两端共用预读规则。折叠步骤不一定撑高页面，每次边界前进后都重新判断是否仍在预读区。 */
export function HistoryBoundary({ direction, edgeId, hasMore, loading, onLoad }: {
  direction: "older" | "newer";
  edgeId: string | undefined;
  hasMore: boolean;
  loading: boolean;
  onLoad: () => Promise<void>;
}) {
  const older = direction === "older";
  const { scrollRef } = useStickToBottomContext();
  const rowRef = useRef<HTMLDivElement>(null);
  const latest = useRef({ onLoad, loading });
  latest.current = { onLoad, loading };
  const busy = useRef<string | null>(null);
  const pin = useRef<ReturnType<typeof pinFirstMessage>>(null);
  const [failure, setFailure] = useState<{ id: string; reason: string } | null>(null);
  const failed = failure && failure.id === edgeId;

  const load = useCallback(async () => {
    if (!edgeId || busy.current === edgeId || latest.current.loading) return;
    busy.current = edgeId;
    setFailure(null);
    const scroller = scrollRef.current;
    if (older && scroller) pin.current = pinFirstMessage(scroller);
    try {
      await latest.current.onLoad();
    } catch (error) {
      if (error instanceof DOMException && error.name === "AbortError") return;
      setFailure({ id: edgeId, reason: error instanceof Error ? error.message : String(error) });
      pin.current = null;
    } finally {
      if (busy.current === edgeId) busy.current = null;
    }
  }, [edgeId, older, scrollRef]);

  // 请求发出后继续滚动，以用户最后读到的位置为准。空闲滚动不读取布局。
  useEffect(() => {
    const scroller = scrollRef.current;
    if (!scroller || !older || !hasMore) return;
    const record = () => {
      if (busy.current || latest.current.loading) pin.current = pinFirstMessage(scroller);
    };
    scroller.addEventListener("scroll", record, { passive: true });
    return () => scroller.removeEventListener("scroll", record);
  }, [older, hasMore, scrollRef]);

  // 浏览器绘制前只补偿插入造成的偏移。原生滚动锚定已生效时差值为零。
  useLayoutEffect(() => {
    const scroller = scrollRef.current;
    const previous = pin.current;
    pin.current = null;
    if (!scroller || !previous) return;
    const anchor = scroller.querySelector<HTMLElement>(`.web-message-anchor[data-message-id="${CSS.escape(previous.id)}"]`);
    if (anchor) scroller.scrollTop += anchor.getBoundingClientRect().top - scroller.getBoundingClientRect().top - previous.top;
  }, [edgeId, scrollRef]);

  useEffect(() => {
    const row = rowRef.current;
    const root = scrollRef.current;
    if (!hasMore || !row || !root || typeof IntersectionObserver === "undefined") return;
    // 在抵达边缘之前留出接近一屏的加载时间。失败时边界不变，留给用户显式重试。
    const margin = Math.max(240, Math.round(root.clientHeight * 0.8));
    const observer = new IntersectionObserver((entries) => {
      if (entries.some((entry) => entry.isIntersecting)) void load();
    }, { root, rootMargin: older ? `${margin}px 0px 0px` : `0px 0px ${margin}px` });
    observer.observe(row);
    return () => observer.disconnect();
  }, [hasMore, load, older, scrollRef]);

  if (!hasMore) return <p className="desktop-history-start">对话开头</p>;
  const label = older ? "更早的消息" : "之后的消息";
  return <div ref={rowRef} className={older ? "desktop-history-loader" : "desktop-history-loader history-window-end"}
    data-loading={loading || undefined}>
    {loading ? <span role="status"><i className="desktop-history-loader__spinner" aria-hidden="true" />正在加载{label}</span>
      : failed ? <button type="button" title={failure.reason} onClick={() => void load()}>加载{label}失败，重试</button>
      : <button type="button" onClick={() => void load()}>{older ? "↑" : "↓"} {label}</button>}
  </div>;
}

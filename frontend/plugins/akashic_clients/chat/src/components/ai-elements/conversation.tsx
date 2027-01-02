"use client";

import { cn } from "@/lib/utils";
import { createContext, useContext, useLayoutEffect, useMemo, useRef, type ComponentProps } from "react";
import { watchUsage } from "@/usage-telemetry";
import { observeReadingScroll } from "@/reading-scroll";

function useScrollControls() {
  const scrollRef = useRef<HTMLDivElement>(null);
  const contentRef = useRef<HTMLDivElement>(null);
  const followingRef = useRef(true);

  return useMemo(() => ({
    scrollRef, contentRef, followingRef,
    stopScroll() { followingRef.current = false; },
    scrollToBottom(behavior: ScrollBehavior = "smooth") {
      followingRef.current = true;
      const el = scrollRef.current;
      if (el) el.scrollTo({ top: el.scrollHeight, behavior });
    },
  }), []);
}

export type ConversationScroll = ReturnType<typeof useScrollControls>;
const ScrollContext = createContext<ConversationScroll | null>(null);
export function useConversationScroll() {
  return useContext(ScrollContext)!;
}

export function Conversation({ className, ...props }: ComponentProps<"div">) {
  const controls = useScrollControls();
  return <ScrollContext.Provider value={controls}>
    <div className={cn("relative flex-1 overflow-y-hidden", className)} role="log" {...props} />
  </ScrollContext.Provider>;
}

export function ConversationContent({ className, sessionId, ...props }: ComponentProps<"div"> & { sessionId?: string }) {
  const { scrollRef, contentRef, followingRef, stopScroll } = useConversationScroll();
  useLayoutEffect(() => {
    const scroller = scrollRef.current!;
    // 与阅读位置共用布局后的采样。滚动事件本身不读几何，也不更新 React。
    // 会话复用滚动节点，跟随与方向基准只属于当前会话。阅读位置恢复随后可接管。
    followingRef.current = true;
    let lastTop = 0;
    const stopUsage = sessionId ? watchUsage(scroller, sessionId) : undefined;
    const unsubscribe = observeReadingScroll(scroller, ({ top, gap }) => {
      if (top < lastTop && gap > 1) stopScroll();
      else if (top > lastTop && gap <= 70 && !scroller.dataset.turnAnchored) followingRef.current = true;
      lastTop = top;
    });
    const wheel = (event: WheelEvent) => { if (event.deltaY < 0) stopScroll(); };
    let touchY = 0;
    const touchStart = (event: TouchEvent) => {
      const y = event.touches[0]?.clientY;
      if (y === undefined) return;
      touchY = y;
    };
    const touchMove = (event: TouchEvent) => {
      const y = event.touches[0]?.clientY;
      if (y === undefined) return;
      if (y > touchY) stopScroll();
      touchY = y;
    };
    scroller.addEventListener("touchstart", touchStart, { passive: true });
    scroller.addEventListener("touchmove", touchMove, { passive: true });
    scroller.addEventListener("wheel", wheel, { passive: true });
    // 软键盘可能只改变视口。直接用两份布局结果，内容未溢出时不写 scrollTop。
    let height = 0;
    let viewport = 0;
    const resize = new ResizeObserver(entries => {
      for (const entry of entries) {
        if (entry.target === scroller) viewport = entry.contentRect.height;
        else height = entry.borderBoxSize[0].blockSize;
      }
      if (viewport && height > viewport && followingRef.current && !scroller.dataset.turnAnchored) {
        // 自己发出的滚动稍后才采样，不能把它当成用户重新滑到底。
        lastTop = Math.round(height - viewport);
        scroller.scrollTop = height;
      }
    });
    resize.observe(scroller);
    resize.observe(contentRef.current!, { box: "border-box" });
    return () => {
      resize.disconnect();
      stopUsage?.();
      unsubscribe();
      scroller.removeEventListener("touchstart", touchStart);
      scroller.removeEventListener("touchmove", touchMove);
      scroller.removeEventListener("wheel", wheel);
    };
  }, [contentRef, followingRef, scrollRef, sessionId, stopScroll]);

  return <div ref={scrollRef} className="conversation-scroll" data-usage-session={sessionId}>
    <div ref={contentRef} className={cn("flex flex-col", className)} {...props} />
  </div>;
}

export type ConversationEmptyStateProps = ComponentProps<"div"> & {
  title?: string;
  description?: string;
  icon?: React.ReactNode;
};

export const ConversationEmptyState = ({
  className,
  title = "No messages yet",
  description = "Start a conversation to see messages here",
  icon,
  children,
  ...props
}: ConversationEmptyStateProps) => (
  <div
    className={cn(
      "flex size-full flex-col items-center justify-center gap-3 p-8 text-center",
      className
    )}
    {...props}
  >
    {children ?? (
      <>
        {icon && <div className="text-muted-foreground">{icon}</div>}
        <div className="space-y-1">
          <h3 className="font-medium text-sm">{title}</h3>
          {description && (
            <p className="text-muted-foreground text-sm">{description}</p>
          )}
        </div>
      </>
    )}
  </div>
);

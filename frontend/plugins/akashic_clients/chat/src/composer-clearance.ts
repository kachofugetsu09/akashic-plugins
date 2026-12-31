import { afterLayout } from "./after-layout";
import { observeReadingScroll } from "./reading-scroll";
import type React from "react";
import { useEffect } from "react";

// 输入卡浮在消息区底部，展开（多行、附件、引用、排队、触屏聚焦）时会长高；消息区底部留白只按紧凑态预留，
// 多出来的部分写进 --composer-grown，留白与回到底部按钮一起让开，最新一条回复不会被盖在卡片下面。
export function useComposerClearance(wrapRef: React.RefObject<HTMLDivElement | null>): void {
  // 必要 effect：输入卡高度只能在布局后量到。
  useEffect(() => {
    const wrap = wrapRef.current;
    const main = wrap?.closest<HTMLElement>(".chat-main");
    const scroller = main?.querySelector<HTMLElement>(".conversation-scroll");
    if (!wrap || !main || !scroller) return;
    // 1. 记下最近一次滚动时是否停在底部；留白变大时只有贴底的读者需要跟下去，往上翻着读的不动。
    let pinned = true;
    const unsubscribe = observeReadingScroll(scroller, ({ gap }) => { pinned = gap <= 4; });
    // 同值守护：输入卡高度不变时不重复写自定义属性，避免多余的失效与样式重算；
    // 0 与未设置等价（消费端 var(--composer-grown, 0px) 兜底），初始紧凑态不写。
    let lastGrown = 0;
    let cancel: (() => void) | undefined;
    const sync = ([entry]: ResizeObserverEntry[]) => {
      const style = getComputedStyle(main);
      const rem = parseFloat(getComputedStyle(document.documentElement).fontSize) || 16;
      const length = (name: string) => {
        const value = style.getPropertyValue(name).trim();
        return value.endsWith("rem") ? parseFloat(value) * rem : parseFloat(value) || 0;
      };
      // 生成中的统计行本来就在预算里，不重复计入。
      const grown = Math.max(0, Math.round(entry.borderBoxSize[0].blockSize - length("--composer-compact-h")));
      if (grown !== lastGrown) {
        lastGrown = grown;
        if (grown === 0) main.style.removeProperty("--composer-grown");
        else main.style.setProperty("--composer-grown", `${grown}px`);
      }
      // 2. 紧凑高度本身也会随聚焦态变化（窄屏），所以无论哪种长高，贴底时都把底部重新露出来；
      //    正在把本轮提问锚定在阅读区顶缘时不再拉回底部。
      cancel?.();
      cancel = afterLayout(scroller, () => {
        if (pinned && !scroller.dataset.turnAnchored) scroller.scrollTop = scroller.scrollHeight;
      });
    };
    const observer = new ResizeObserver(sync);
    observer.observe(wrap, { box: "border-box" });
    return () => {
      cancel?.();
      observer.disconnect();
      unsubscribe();
      main.style.removeProperty("--composer-grown");
    };
  }, [wrapRef]);
}

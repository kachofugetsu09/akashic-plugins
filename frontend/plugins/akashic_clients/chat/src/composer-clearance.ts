import type React from "react";
import { useEffect } from "react";

// 输入卡高度直接取布局结果。紧凑态的下限由 CSS 计算，避免在断点属性刚写入时回读样式。
export function useComposerClearance(wrapRef: React.RefObject<HTMLDivElement | null>): void {
  useEffect(() => {
    const wrap = wrapRef.current;
    const main = wrap?.closest<HTMLElement>(".chat-main");
    if (!wrap || !main) return;
    const observer = new ResizeObserver(([entry]) => {
      const height = Math.round(entry.borderBoxSize[0].blockSize);
      if (height && main.style.getPropertyValue("--composer-measured-h") !== `${height}px`) {
        main.style.setProperty("--composer-measured-h", `${height}px`);
      }
    });
    observer.observe(wrap, { box: "border-box" });
    return () => {
      observer.disconnect();
      main.style.removeProperty("--composer-measured-h");
    };
  }, [wrapRef]);
}

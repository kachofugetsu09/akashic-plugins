// 首次 ResizeObserver 回调在浏览器完成布局之后、绘制之前。rAF 仍可能与 React 提交在同一帧。
export function afterLayout(element: Element, run: () => void): () => void {
  const observer = new ResizeObserver(() => {
    observer.disconnect();
    if (element.isConnected) run();
  });
  observer.observe(element);
  return () => observer.disconnect();
}

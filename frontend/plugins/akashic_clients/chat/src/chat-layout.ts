import { createContext } from "react";

// 聊天的响应式断点按聊天根节点自身的宽度判断，不按窗口宽度：聊天只占外壳页面的一部分（工作台展开时更窄）。
// 样式表读 frame 上的属性（data-chat-width 列出已满足的 max-width 断点），脚本读 chatLayout()；两边同一个来源。
// rem 断点保留原媒体查询的语义：随用户的默认字号缩放（外壳不改 html 的字号，根节点字号就是默认字号）。
const MAX_WIDTHS: readonly (readonly [token: string, px: (rem: number) => number])[] = [
  ["820", () => 820], ["600", () => 600], ["36rem", (rem) => 36 * rem], ["32rem", (rem) => 32 * rem], ["480", () => 480],
];
const WIDE = 1200;
const LOW = "(max-height: 30rem)";
const SHORT_COARSE = "(max-height: 30rem) and (pointer: coarse)";
const TOUCH = "(hover: none)";

export interface ChatLayout {
  /** 紧凑外壳：宽度不超过 820px，或横屏手机这类矮的触屏。 */
  compact: boolean;
  /** 宽桌面被工作台挤窄时，临时浮出原有侧栏，不切换到触屏抽屉。 */
  floatingRail: boolean;
  /** 窄阅读列：宽度不超过 36rem。 */
  narrow: boolean;
  /** 右侧留白放得下提问目录：宽度至少 1200px。 */
  wide: boolean;
}

let current: ChatLayout = { compact: false, floatingRail: false, narrow: false, wide: true };
let portalRoot: HTMLElement | null = null;
const listeners = new Set<() => void>();

export function chatLayout(): ChatLayout {
  return current;
}

/** 供空间外壳（ChatSpaceShell）隔离自身弹层挂载点，避免外部空间的 Radix 菜单挂到隐藏的主聊天或 body 上。 */
export const ChatPortalContext = createContext<HTMLElement | null>(null);

// 弹层（对话框、菜单、浮动按钮）挂进聊天根节点：同文档挂载时才能命中按根节点写的布局与作用域样式。
export function chatPortalRoot(): HTMLElement {
  return portalRoot ?? document.body;
}

export function subscribeChatLayout(listener: () => void): () => void {
  listeners.add(listener);
  return () => { listeners.delete(listener); };
}

function toggle(frame: HTMLElement, name: string, on: boolean): void {
  // 同值写入也会触发属性失效，让挂在根节点断点属性上的所有规则全子树重匹配。
  if (on) { if (!(name in frame.dataset)) frame.dataset[name] = ""; }
  else if (name in frame.dataset) delete frame.dataset[name];
}

export function observeChatLayout(frame: HTMLElement, publish = true, onCompact?: (compact: boolean) => void): () => void {
  if (publish) portalRoot = frame;
  const low = window.matchMedia(LOW);
  const shortCoarse = window.matchMedia(SHORT_COARSE);
  const desktop = window.matchMedia("(min-width: 821px) and (hover: hover) and (pointer: fine)");
  const touch = window.matchMedia(TOUCH);
  const apply = (width: number, rem: number) => {
    // 隐藏空间的 0 宽不改变侧栏状态。ResizeObserver 的布局宽度不受 transform 投影影响。
    if (width <= 0) return;
    const isLow = low.matches;
    const short = shortCoarse.matches;
    const isTouch = touch.matches;
    const floatingRail = publish && width <= 820 && desktop.matches;
    const tokens = MAX_WIDTHS.filter(([, px]) => width <= px(rem)).map(([token]) => token).join(" ");
    if (frame.dataset.chatWidth !== tokens) frame.dataset.chatWidth = tokens;
    toggle(frame, "chatWide", width >= WIDE);
    toggle(frame, "chatLow", isLow);
    toggle(frame, "chatShort", short);
    toggle(frame, "chatTouch", isTouch);
    toggle(frame, "chatFloatingRail", floatingRail);
    onCompact?.(width <= 820 || short);
    if (!publish) return;
    const next = { floatingRail, compact: width <= 820 || short, narrow: width <= 36 * rem, wide: width >= WIDE };
    if (next.floatingRail === current.floatingRail && next.compact === current.compact && next.narrow === current.narrow && next.wide === current.wide) return;
    current = next;
    for (const listener of [...listeners]) listener();
  };
  // 首次挂载前同步确定断点。之后媒体查询只请求重新观察，等本轮布局给出实际宽度。
  // 根字号可独立于窗口和 frame 改变，用脱离文档流的标尺一起观察。
  const ruler = document.createElement("div");
  ruler.style.cssText = "position:fixed;inset:0 auto auto 0;width:1rem;height:0;visibility:hidden;pointer-events:none";
  document.body.append(ruler);
  let width = frame.clientWidth;
  let rem = Number.parseFloat(getComputedStyle(document.documentElement).fontSize) || 16;
  const observer = new ResizeObserver((entries) => {
    for (const entry of entries) {
      if (entry.target === frame) width = Math.round(entry.contentRect.width);
      else rem = entry.contentRect.width;
    }
    apply(width, rem);
  });
  const refresh = () => {
    observer.unobserve(frame);
    observer.observe(frame);
  };
  observer.observe(frame);
  observer.observe(ruler);
  const queries = [low, shortCoarse, touch, desktop];
  for (const query of queries) query.addEventListener("change", refresh);
  apply(width, rem);
  return () => {
    observer.disconnect();
    ruler.remove();
    for (const query of queries) query.removeEventListener("change", refresh);
    if (portalRoot === frame) portalRoot = null;
  };
}

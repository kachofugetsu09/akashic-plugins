import { webTurnTrace } from "./web-turn-trace";
import type { ChatHostLink } from "@akashic/conversation-ui-v1";
export type { ChatHostLink, ChatHandle } from "@akashic/conversation-ui-v1";
// 聊天与所在宿主之间的接口：conversation_ui 在外壳页面里挂载聊天时实现（ADR 0126）；夹具页面给空实现。

let link: ChatHostLink | null = null;
let keyScope: HTMLElement | null = null;

export function hostLink(): ChatHostLink | null {
  return link;
}

// 页面上还有工作台等区域：window 级的按键与拖放只接发生在聊天里的事件；页面没有焦点（body）时，只在聊天可见时接。
export function inChat(target: EventTarget | null): boolean {
  if (keyScope === null) return true;
  if (!shown(keyScope)) return false;
  return !(target instanceof Node) || target === document.body || keyScope.contains(target);
}

// 外壳换页与工作台铺满都保留聊天挂载。先检查祖先是否跳过了整列布局。
function shown(scope: HTMLElement): boolean {
  if (scope.checkVisibility) return scope.checkVisibility({ visibilityProperty: true });
  return scope.isConnected && scope.getClientRects().length > 0 && getComputedStyle(scope).visibility !== "hidden";
}

// 聊天自己的对话框、菜单、选择器（都挂在聊天根节点里）；工作台等区域的常驻列表不算。
export const CHAT_LAYERS = "[role='dialog'], [role='menu'], [role='listbox'], [data-radix-popper-content-wrapper]";

export function chatLayerOpen(selector: string = CHAT_LAYERS): boolean {
  return (keyScope ?? document).querySelector(selector) !== null;
}

export function keyForChat(event: KeyboardEvent): boolean {
  return inChat(event.target);
}

// 聊天根节点即按键与浮层的范围；未挂载时不设范围。
export function setKeyScope(scope: HTMLElement | null): () => void {
  keyScope = scope;
  return () => { if (keyScope === scope) keyScope = null; };
}

// 同一文档只有一个聊天；后连上的宿主取代前一个，断开时只撤自己。
export function connectHost(next: ChatHostLink): () => void {
  link = next;
  webTurnTrace.connect(next.telemetry);
  const visibility = () => webTurnTrace.visibility();
  document.addEventListener("visibilitychange", visibility);
  // 纯界面动作统一从捕获阶段量到下一帧。异步的发送和切会话由控制器结算。
  const click = (event: MouseEvent) => {
    if (link !== next || !(event.target instanceof Element)) return;
    const action = event.target.closest<HTMLElement>("[data-perf]")?.dataset.perf;
    if (action && ["chat.nav.toggle", "chat.tool.toggle", "chat.attachment.open", "chat.space.switch", "chat.workbench.toggle"].includes(action)) {
      measureClick(action);
    }
  };
  document.addEventListener("click", click, true);
  return () => {
    document.removeEventListener("click", click, true);
    document.removeEventListener("visibilitychange", visibility);
    if (link === next) {
      webTurnTrace.connect();
      link = null;
    }
  };
}

export function measureClick(action: string) {
  const op = link?.telemetry?.begin(action);
  if (!op) return;
  op.mark("click");
  requestAnimationFrame(() => { op.mark("next_frame_est"); op.end(); });
}

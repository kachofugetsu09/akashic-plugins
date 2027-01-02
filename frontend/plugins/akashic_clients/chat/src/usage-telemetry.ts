import type { WebUsageEvent } from "@akashic/conversation-ui-v1";
import { hostLink } from "./chat-host";
import { timelineText, type TimelineMessage } from "./message-timeline";
import { observeReadingScroll } from "./reading-scroll";

export function usage(event: WebUsageEvent) {
  if (event.session_id) hostLink()?.telemetry?.usage?.(event);
}

// 复制完成时选区、弹窗或会话可能已变。在动作发起时取来源，不读正文或布局。
export function usageSource(node: Element | null) {
  if (!hostLink()?.telemetry?.usage) return;
  const row = node?.closest<HTMLElement>(".web-message-anchor");
  const session_id = row?.closest<HTMLElement>(".conversation-scroll")?.dataset.usageSession;
  if (!session_id || !row) return;
  const { messageId: message_id, messageSeq } = row.dataset;
  return { session_id, message_id, message_seq: messageSeq ? Number(messageSeq) : undefined };
}

export function trackCopy(source: ReturnType<typeof usageSource>, target: "message" | "code" | "tool" | "attachment") {
  if (source) usage({ ...source, kind: "use", action: "copy", target });
}

type Observe = (row: Element, message: TimelineMessage) => () => void;
const observers = new WeakMap<Element, Observe>();

export function observeReply(row: Element, message: TimelineMessage) {
  const root = row.closest(".conversation-scroll");
  return root ? observers.get(root)?.(row, message) : undefined;
}

interface View {
  message: TimelineMessage;
  row: Element;
  since: number;
  visible: number;
  active: number;
  depth: number;
  manual: boolean;
  timer?: number;
}

export function watchUsage(root: HTMLElement, session_id: string) {
  const link = hostLink();
  const telemetry = link?.telemetry;
  if (!session_id || !telemetry?.usage) return;
  const rows = new Map<Element, TimelineMessage>();
  const views = new Map<string, View>();
  let lastInput = telemetry.lastInputAt ?? -Infinity, gesture = -Infinity;
  let manualScroll = -Infinity;
  let shown = true;
  let paused = document.hidden;

  function accrue(view: View, now: number) {
    if (manualScroll >= view.since) view.manual = true;
    view.visible += Math.max(0, now - view.since);
    view.active += Math.max(0, Math.min(now, lastInput + 30000) - view.since);
    view.since = now;
  }

  function finish(view: View) {
    clearTimeout(view.timer);
    const { message, visible, active, manual, depth } = view;
    views.delete(message.id);
    if (!manual && visible < 300) return;
    const text = timelineText(message);
    const form = message.attachments.length ? (text ? "mixed" : "attachment")
      : /^ {0,3}(?:```|~~~)/m.test(text) ? "code" : "text";
    usage({ kind: "view", session_id, message_id: message.id, message_seq: message.seq,
      visible_ms: Math.round(visible), active_ms: Math.round(active), depth, manual, chars: text.length, form });
  }

  function leave(id: string, now: number) {
    const view = views.get(id);
    if (!view || view.timer) return;
    accrue(view, now);
    view.timer = window.setTimeout(() => finish(view), 300);
  }

  const observer = new IntersectionObserver(entries => {
    if (paused || document.hidden) return;
    for (const entry of entries) {
      const message = rows.get(entry.target);
      if (!message) continue;
      const { boundingClientRect: box, intersectionRect: clip, rootBounds, time } = entry;
      if (!entry.isIntersecting || !clip.height || !clip.width || !box.height) {
        leave(message.id, time);
        continue;
      }
      let view = views.get(message.id);
      if (!view) {
        view = { message, row: entry.target, since: time, visible: 0, active: 0, depth: 0, manual: false };
        views.set(message.id, view);
      } else if (view.timer) {
        clearTimeout(view.timer);
        view.timer = undefined;
        view.row = entry.target;
        view.since = time;
      }
      const bottom = Math.min(clip.bottom, rootBounds?.bottom ?? clip.bottom);
      view.depth = Math.min(1, Math.max(view.depth, Math.ceil(4 * (bottom - box.top) / box.height) / 4));
      if (time >= manualScroll && time - manualScroll < 150) view.manual = true;
    }
  }, { root, threshold: [0, 0.25, 0.5, 0.75, 1] });

  observers.set(root, (row, message) => {
    rows.set(row, message);
    if (!paused) observer.observe(row);
    return () => {
      observer.unobserve(row);
      rows.delete(row);
      leave(message.id, performance.now());
    };
  });

  const input = (event: Event) => {
    if (paused) return;
    const now = performance.now();
    // 续接活动窗口前先扣掉长时间闲置的部分。
    if (now - lastInput > 30000) {
      for (const view of views.values()) if (!view.timer) accrue(view, now);
    }
    lastInput = now;
    if (event.target instanceof Node && root.contains(event.target)) gesture = now;
  };
  // 长文中段的交叉比例可能保持不变。停滚后只让可见行重新取得异步快照。
  const unsubscribe = observeReadingScroll(root, () => {
    const now = performance.now();
    if (now - gesture < 1000) manualScroll = now;
  });
  const settled = () => {
    if (performance.now() - manualScroll > 1000) return;
    for (const { row, timer } of views.values()) {
      if (!timer) { observer.unobserve(row); observer.observe(row); }
    }
  };
  const pause = () => {
    paused = true;
    observer.disconnect();
    const now = performance.now();
    for (const view of views.values()) {
      if (!view.timer) accrue(view, now);
      finish(view);
    }
    lastInput = gesture = manualScroll = -Infinity;
  };
  const visibility = () => {
    if (document.hidden || !shown) pause();
    else if (paused) {
      paused = false;
      lastInput = telemetry.lastInputAt ?? -Infinity;
      for (const row of rows.keys()) observer.observe(row);
    }
  };
  const inspect = (event: MouseEvent) => {
    if (!event.isTrusted || !(event.target instanceof Element)) return;
    const button = event.target.closest<HTMLButtonElement>("button[data-perf]");
    const action = button?.dataset.perf;
    if (action !== "chat.attachment.open" && !(action === "chat.tool.toggle" && button?.getAttribute("aria-expanded") === "false")) return;
    const source = usageSource(button);
    if (source) usage({ ...source, kind: "inspect", action: action === "chat.tool.toggle" ? "tool_expand" : "attachment_open" });
  };
  const detach = telemetry.onUsageLeave?.(pause);
  const detachVisibility = link?.onChatVisibility?.(visible => {
    shown = visible;
    visibility();
  });
  const listeners = new AbortController();
  const options = { signal: listeners.signal, passive: true, capture: true };
  document.addEventListener("pointerdown", input, options);
  document.addEventListener("keydown", input, options);
  root.addEventListener("click", inspect, options);
  root.addEventListener("wheel", input, options);
  root.addEventListener("scrollend", settled, { signal: listeners.signal });
  document.addEventListener("visibilitychange", visibility, options);
  window.addEventListener("pageshow", visibility, options);
  return () => {
    pause();
    observers.delete(root);
    unsubscribe();
    detachVisibility?.();
    detach?.();
    listeners.abort();
  };
}

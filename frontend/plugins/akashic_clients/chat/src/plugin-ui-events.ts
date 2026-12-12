import { definitions } from "./plugin-ui-definitions";

// 插件推送按“插件|revision|会话”记住最新一帧，晚挂载的界面先拿到当前状态；换代后旧代的帧（包括它的 null）
// 碰不到新代界面。新代帧可能先于新目录到达，所以目录激活时只清掉被这次激活确认退役的 revision，其余留着。
const pushed = new Map<string, Record<string, unknown>>();
const pushListeners = new Map<string, Set<(value: Record<string, unknown> | null) => void>>();

function pushKey(pluginId: string, revision: string, sessionId: string): string {
  return JSON.stringify([pluginId, revision, sessionId]);
}

// 结束帧是尽力送达的：同一插件与会话只留当前 revision 和最新到达的一个未确认 revision，丢了 null 也不会越攒越多。
function capPushes(pluginId: string, latest: string, sessionId: string) {
  const current = definitions.get(pluginId)?.revision;
  for (const key of pushed.keys()) {
    const [id, revision, session] = JSON.parse(key) as [string, string, string];
    if (id === pluginId && session === sessionId && revision !== latest && revision !== current) pushed.delete(key);
  }
}

export function retirePushes(retired: ReadonlySet<string>) {
  for (const key of pushed.keys()) {
    const [pluginId, revision] = JSON.parse(key) as [string, string, string];
    if (retired.has(JSON.stringify([pluginId, revision]))) pushed.delete(key);
  }
}

function deliverPush(key: string, value: Record<string, unknown> | null) {
  for (const listener of pushListeners.get(key) ?? []) {
    try { listener(value); }
    catch (error) { console.error(`[plugin-ui] push listener failed: ${key}`, error); }
  }
}

const slotInvalidationListeners = new Map<string, Set<() => void>>();

/** 订阅某全局插槽的失效通知（例如 navigation.groups）。 */
export function onPluginUiSlotInvalidated(slot: string, listener: () => void): () => void {
  const listeners = slotInvalidationListeners.get(slot) ?? new Set();
  slotInvalidationListeners.set(slot, listeners);
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
    if (!listeners.size) slotInvalidationListeners.delete(slot);
  };
}

/** WebSocket 上的插件插槽失效帧；不是该帧时返回 false，交给其他解析器。 */
export function receivePluginUiSlotInvalidated(value: unknown): boolean {
  if (typeof value !== "object" || value === null || (value as { type?: unknown }).type !== "plugin_ui.slot_invalidated") return false;
  const frame = value as Record<string, unknown>;
  if (typeof frame.slot !== "string" || !frame.slot || typeof frame.epoch !== "number" || !Number.isInteger(frame.epoch) || frame.epoch < 1) {
    throw new Error("插件插槽失效帧无效");
  }
  for (const listener of [...(slotInvalidationListeners.get(frame.slot) ?? [])]) {
    try { listener(); }
    catch (error) { console.error(`[plugin-ui] slot invalidation listener failed: ${frame.slot}`, error); }
  }
  return true;
}

/** WebSocket 上的插件推送帧；不是该帧时返回 false，交给其他解析器。 */
export function receivePluginUiEvent(value: unknown, activeSessionId: string): boolean {
  if (typeof value !== "object" || value === null || (value as { type?: unknown }).type !== "plugin_ui.event") return false;
  const frame = value as Record<string, unknown>;
  const state = frame.value;
  if (typeof frame.plugin_id !== "string" || typeof frame.plugin_revision !== "string" || typeof frame.session_id !== "string"
    || (state !== null && (typeof state !== "object" || Array.isArray(state)))) throw new Error("插件推送帧无效");
  // 已换会话时，旧订阅在途的帧不能重新填回被清空的状态。
  if (frame.session_id !== activeSessionId) return true;
  const key = pushKey(frame.plugin_id, frame.plugin_revision, frame.session_id);
  // null 表示流已结束，直接忘掉这个键，长连接跨会话不会越攒越多。
  if (state === null) pushed.delete(key);
  else {
    pushed.set(key, state as Record<string, unknown>);
    capPushes(frame.plugin_id, frame.plugin_revision, frame.session_id);
  }
  deliverPush(key, state as Record<string, unknown> | null);
  return true;
}

/** 连接结束时全部推送状态失效；重连后的基线帧再装回。 */
export function resetPluginUiEvents() {
  const keys = [...pushed.keys()];
  pushed.clear();
  keys.forEach((key) => deliverPush(key, null));
}

/** 连接保留、只换跟随的会话切换：旧会话的推送状态即刻失效，回到它时由新跟随的基线帧重建。 */
export function invalidatePluginUiSession(sessionId: string) {
  const keys = [...pushed.keys()]
    .filter((key) => (JSON.parse(key) as [string, string, string])[2] === sessionId);
  for (const key of keys) {
    pushed.delete(key);
    deliverPush(key, null);
  }
}

export function subscribePush(pluginId: string, revision: string, sessionId: string | undefined, callback: (value: Record<string, unknown> | null) => void): () => void {
  if (!sessionId) return () => undefined;
  const key = pushKey(pluginId, revision, sessionId);
  const listeners = pushListeners.get(key) ?? new Set();
  pushListeners.set(key, listeners);
  listeners.add(callback);
  const latest = pushed.get(key);
  if (latest) callback(latest);
  return () => {
    listeners.delete(callback);
    if (!listeners.size) pushListeners.delete(key);
  };
}

import { hostLink } from "./chat-host";
import { createUuid as createRequestId } from "./browser-uuid.ts";
import { PluginUiQueryQueue } from "./plugin-ui-query-queue";
import { PluginUiResultCache } from "./plugin-ui-result-cache";
import type { PluginUiQueryOptions, PluginUiSlotName } from "@akashic/chat-ui-v1";

export interface PluginUiResult {
  requestId: string;
  resultJson?: string;
  error?: string;
}

interface PendingQuery {
  pluginId: string;
  method: string;
  sessionId?: string;
  messageId?: string;
  queuedAt: number;
  sentAt?: number;
  resolve: (value: Record<string, unknown>) => void;
  reject: (error: Error) => void;
  ownerId: string;
  timeout?: number;
  cacheKey?: string;
  sharedKey?: string;
  interactive: boolean;
  slot: PluginUiSlotName;
  started: boolean;
  abort: AbortController;
  send: () => void;
}

const pendingQueries = new PluginUiQueryQueue<PendingQuery>(
  (request) => request.interactive,
);
const immutableResults = new PluginUiResultCache();
const sharedQueries = new Map<string, {
  requestId: string;
  promise: Promise<Record<string, unknown>>;
  owners: Set<string>;
}>();

export function receivePluginUiResult(response: PluginUiResult) {
  const request = pendingQueries.get(response.requestId);
  if (!request) return;
  tracePluginQuery(response.requestId, request, response.error ? "failed" : "received");
  completePending(response.requestId, request);
  if (response.error) {
    request.reject(new Error(response.error));
    return;
  }
  try {
    const resultJson = response.resultJson ?? "{}";
    const result = JSON.parse(resultJson) as Record<string, unknown>;
    if (
      request.cacheKey
      && result.pending !== true
      && Object.values(result).some((value) => value !== null)
    ) {
      immutableResults.set(request.cacheKey, resultJson);
    }
    request.resolve(result);
  } catch (error) {
    request.reject(error instanceof Error ? error : new Error("插件响应 JSON 无效"));
  }
}

export type PluginQuery = {
  pluginId: string; pluginRevision: string; ownerId: string; slot: PluginUiSlotName;
  sessionId?: string; messageId?: string; method: string; payload: Record<string, unknown>;
  options: PluginUiQueryOptions; prefetch: boolean;
};

/** 相同的内存查询共用请求。最后一个挂载撤销时只取消未发出的预取。 */
export function enqueuePluginQuery(
  { pluginId, pluginRevision, ownerId, slot, sessionId, messageId, method, payload, options, prefetch }: PluginQuery,
  send: (signal: AbortSignal) => Promise<Record<string, unknown>>,
): Promise<Record<string, unknown>> {
  // 参数只在插件调用边界校验；缓存沿用原有插件、消息与版本身份。
  if (method.length < 1 || method.length > 256) return Promise.reject(new Error("插件方法名无效"));
  let encoded: string;
  try {
    encoded = JSON.stringify(payload);
  } catch (error) {
    return Promise.reject(error instanceof Error ? error : new Error("插件参数无法序列化"));
  }
  if (new TextEncoder().encode(encoded).byteLength > 64 * 1024) {
    return Promise.reject(new Error("插件参数超过 64 KiB"));
  }
  const cacheKey = options.cache === "immutable" || options.cache === "memory"
    ? pluginQueryCacheKey(pluginId, pluginRevision, method, encoded, sessionId) : undefined;
  const cachedJson = cacheKey === undefined ? undefined : immutableResults.get(cacheKey);
  if (cachedJson !== undefined) return Promise.resolve(JSON.parse(cachedJson) as Record<string, unknown>);
  const sharedKey = options.cache === "memory" ? cacheKey : undefined;
  const shared = sharedKey === undefined ? undefined : sharedQueries.get(sharedKey);
  if (shared) {
    shared.owners.add(ownerId);
    const request = pendingQueries.get(shared.requestId)!;
    if (!prefetch && !request.started) request.interactive = true;
    drainQueryQueue();
    return shared.promise;
  }

  // 2. 同一内存缓存键共享一个有界请求。
  const requestId = createRequestId();
  const requestOwnerId = sharedKey === undefined ? ownerId : createOwnerId();
  const promise = new Promise<Record<string, unknown>>((resolve, reject) => {
    const abort = new AbortController();
    const request: PendingQuery = {
      resolve, reject, ownerId: requestOwnerId, cacheKey, sharedKey, slot, started: false, abort,
      pluginId, method, sessionId, messageId, queuedAt: performance.now(),
      // 已挂载的槽位是用户正在看的内容，走交互通道；只有预取占后台名额。
      interactive: !prefetch,
      send: () => {
        request.sentAt = performance.now();
        tracePluginQuery(requestId, request, "sent");
        request.timeout = window.setTimeout(() => {
          tracePluginQuery(requestId, request, "timeout");
          rejectOwnerPending(requestOwnerId, "插件请求超时");
        }, 30_000);
        void send(abort.signal).then(
          (result) => receivePluginUiResult({ requestId, resultJson: JSON.stringify(result) }),
          (error: unknown) => {
            const pending = pendingQueries.get(requestId);
            if (!pending) return;
            tracePluginQuery(requestId, pending, "failed");
            completePending(requestId, pending);
            pending.reject(error instanceof Error ? error : new Error("插件查询失败"));
          },
        );
      },
    };
    try {
      pendingQueries.enqueue(requestId, request);
      tracePluginQuery(requestId, request, "queued");
    } catch (error) {
      reject(error instanceof Error ? error : new Error("插件请求无法入队"));
    }
  });
  if (sharedKey !== undefined && pendingQueries.get(requestId)) {
    sharedQueries.set(sharedKey, { requestId, promise, owners: new Set([ownerId]) });
  }
  drainQueryQueue();
  return promise;
}

/** 未发出的孤立预取直接撤销；在途读取最多继续到现有传输期限。 */
export function releaseQueryOwner(ownerId: string) {
  for (const shared of sharedQueries.values()) {
    shared.owners.delete(ownerId);
    const request = pendingQueries.get(shared.requestId)!;
    if (shared.owners.size === 0 && !request.started) {
      completePending(shared.requestId, request, false);
      request.reject(new Error("插件界面已卸载"));
    }
  }
  rejectOwnerPending(ownerId, "插件界面已卸载");
}

function pluginQueryCacheKey(
  pluginId: string,
  pluginRevision: string,
  method: string,
  payloadJson: string,
  sessionId?: string,
): string {
  return [pluginId, pluginRevision, method, sessionId ?? "", payloadJson].join("\n");
}

function rejectOwnerPending(ownerId: string, message: string) {
  const owned = pendingQueries.removeOwner(ownerId);
  for (const [, request] of owned) {
    if (request.sharedKey) sharedQueries.delete(request.sharedKey);
    window.clearTimeout(request.timeout);
    request.abort.abort();
    request.reject(new Error(message));
  }
  drainQueryQueue();
}

export function invalidateQueries(revisionChanged: boolean) {
  if (revisionChanged) immutableResults.clear();
  const message = "插件界面正在更新";
  const requests = pendingQueries.clear();
  sharedQueries.clear();
  for (const [, request] of requests) {
    window.clearTimeout(request.timeout);
    request.abort.abort();
    request.reject(new Error(message));
  }
  drainQueryQueue();
}

const deferredSlots = new Set<PluginUiSlotName>([
  "message.meta", "turn.before_reasoning", "turn.after_answer", "header.meta", "header.end",
  "composer.status", "scope.meta", "scope.badge", "sidebar.panels", "navigation.groups", "navigation.destinations",
]);
let historyTimer = 0;

// 只延迟尚未发送的预取和辅助槽位。快速连续切换时，上一页的 finally 不能提前解锁新一页。
export function prioritizeHistory(wait: boolean) {
  window.clearTimeout(historyTimer);
  const release = () => {
    if (historyTimer !== timer) return;
    window.clearTimeout(timer);
    historyTimer = 0;
    drainQueryQueue();
  };
  const timer = wait ? window.setTimeout(release, 1500) : 0;
  historyTimer = timer;
  if (!wait) drainQueryQueue();
  return release;
}

function drainQueryQueue() {
  while (true) {
    const next = pendingQueries.startNext(historyTimer ? (request) => !deferredSlots.has(request.slot) : undefined);
    if (!next) return;
    const [requestId, request] = next;
    try {
      request.send();
    } catch (error) {
      tracePluginQuery(requestId, request, "failed");
      completePending(requestId, request, false);
      request.reject(error instanceof Error ? error : new Error("插件请求失败"));
    }
  }
}

function completePending(requestId: string, request: PendingQuery, shouldDrain = true) {
  if (pendingQueries.complete(requestId) !== request) {
    throw new Error("插件请求完成状态失配");
  }
  if (request.sharedKey) sharedQueries.delete(request.sharedKey);
  window.clearTimeout(request.timeout);
  if (shouldDrain) drainQueryQueue();
}

export function createOwnerId(): string {
  return `owner:${createRequestId()}`;
}

/** 复用原生已有的结构日志入口，只记录请求身份和阶段耗时。 */
function tracePluginQuery(requestId: string, request: PendingQuery, phase: string) {
  const duration = Math.round(performance.now() - (request.sentAt ?? request.queuedAt));
  if ((phase === "received" && duration >= 1000) || phase === "failed" || phase === "timeout") {
    hostLink()?.telemetry?.track("query", {
      nested_plugin_id: request.pluginId, action: "plugin.query", slot: request.slot, method: request.method,
      duration, at: Date.now() - duration, outcome: phase,
    });
  }
  console.log(`[akashic-trace] ${JSON.stringify({
    event: `webui.plugin_query.${phase}`, request_id: requestId, owner_id: request.ownerId,
    plugin_id: request.pluginId, method: request.method, slot: request.slot,
    session_id: request.sessionId, message_id: request.messageId, wall_ms: Date.now(),
    elapsed_ms: Math.round((performance.now() - request.queuedAt) * 1000) / 1000,
  })}`);
}

import type { WebDimensions, WebOperation, WebTelemetry } from "@akashic/web-ui-v1";
import { type Input, type Owner, type Sample, watchPerformance } from "./performance-observers";

const ENDPOINT = "/api/client/diagnostics";
const encoder = new TextEncoder();
const bytes = (s: string) => encoder.encode(s).length;
const uid = () => crypto.randomUUID?.() ?? Math.random().toString(36).slice(2);
const page_id = uid();
export const pageContext: Record<string, string> = {};
export const owners = new WeakMap<Element, Owner>();
const recent: Input[] = [];
const queue: Sample[] = [];
const usageQueue: Sample[] = [];
const usageLeave = new Set<() => void>();
const health = { dropped: 0, send_failed: 0 };
let size = 0, timer = 0, fast = 0;
let started = false, requested = false;
let supported: boolean | undefined;

function encode(item: Sample) {
  try {
    return JSON.stringify(item);
  } catch {
    health.dropped++;
    return "";
  }
}

function push(record: Sample) {
  if (supported === false) return;
  const json = encode(record);
  if (!json) return;
  size += bytes(json);
  if (queue.length >= 256) {
    queue.shift();
    health.dropped++;
  }
  queue.push(record);
  if (size >= 24576 || queue.length >= 32) return flushNow();
  if (!timer) timer = window.setTimeout(flushNow, 15000);
  const urgent = record.kind === "error" || record.kind === "turn_stall"
    || (Number(record.duration) >= 250 && (record.kind === "interaction" || record.kind === "loaf"
      || (record.kind === "op" && String(record.action).startsWith("chat."))));
  if (urgent && !fast) fast = window.setTimeout(flushNow, 2000);
}

async function send(body: string, count: number, leaving: boolean) {
  if (leaving && navigator.sendBeacon?.(ENDPOINT, new Blob([body], { type: "application/json" }))) return;
  for (let attempt = 0; attempt < 2; attempt++) {
    let retry = true;
    try {
      const response = await fetch(ENDPOINT, {
        method: "POST", body, priority: "low", keepalive: leaving, headers: { "Content-Type": "application/json" },
      });
      if (response.ok) return;
      retry = response.status >= 500 || response.status === 429;
    } catch { /* 网络异常和 HTTP 失败计入同一健康计数。 */ }
    health.send_failed++;
    if (!retry || attempt || leaving) break;
    await new Promise((resolve) => setTimeout(resolve, 1000));
  }
  health.dropped += count;
}

function record(sample: Sample) {
  if (sample.kind === "icp") {
    const target = queue.find((item) => item.interaction_id === sample.interaction_id);
    if (target) {
      Object.assign(target, { icp_ms: sample.icp_ms, icp_target: sample.icp_target });
      return;
    }
  }
  if (sample.kind !== "input_hist") return push(sample);
  const { plugin_id, slot, action, at } = sample;
  const hist = queue.find((item) => item.kind === "input_hist" && item.plugin_id === plugin_id
    && item.slot === slot && item.action === action);
  const buckets = hist ? hist.buckets as number[] : Array<number>(10).fill(0);
  buckets[Math.min(9, Math.floor(Number(sample.duration) / 8))]++;
  if (hist) hist.last_at = at;
  else push({ kind: "input_hist", plugin_id, slot, action, at, first_at: at, last_at: at, buckets });
}

export function flushNow(leaving = false) {
  if (supported === undefined && !leaving) { requested = true; return; }
  window.clearTimeout(timer);
  window.clearTimeout(fast);
  timer = fast = size = 0;
  requested = false;
  if (supported === false) queue.length = usageQueue.length = 0;
  flushBatch("usage", usageQueue, leaving);
  flushBatch("diag", queue, leaving);
}

function flushBatch(channel: "diag" | "usage", records: Sample[], leaving: boolean) {
  if (!records.length) return;
  const header = JSON.stringify({
    v: 2, channel, page_id, context: pageContext, sent_wall_ms: Date.now(),
    health: { ...health, queue_len: records.length },
  }).slice(0, -1) + ',"records":[';
  const limit = 46080 - bytes(header) - 2;
  let batch: string[] = [], used = 0;
  for (const item of records.splice(0)) {
    const json = encode(item);
    if (!json) continue;
    const n = bytes(json);
    if (n > limit) { health.dropped++; continue; }
    if (batch.length && (used + n > limit || batch.length >= 32)) {
      void send(header + batch.join(",") + "]}", batch.length, leaving);
      batch = [];
      used = 0;
    }
    batch.push(json);
    used += n + 1;
  }
  if (batch.length) void send(header + batch.join(",") + "]}", batch.length, leaving);
}

const errors = new Map<string, { first_at: number; last_at: number; count: number; sent: number; timer: number }>();

function captureError(error: unknown, ctx: WebDimensions = {}) {
  const message = String(error).slice(0, 1000);
  const source = String(ctx.source ?? "").slice(0, 240);
  if (!message || /ResizeObserver loop|^Script error\.?$/.test(message) || /^(chrome|moz)-extension:/.test(source)) return;
  const now = performance.now(), at = Date.now();
  const inputs = recent.filter((input) => now - input.time <= 30000);
  const last = inputs.at(-1);
  const meta = { action: last?.action, plugin_id: last?.plugin_id, slot: last?.slot, ...ctx };
  const key = [meta.plugin_id, ctx.nested_plugin_id, source, message].join("\n");
  const entry = errors.get(key) ?? { first_at: at, last_at: at, count: 0, sent: 0, timer: 0 };
  errors.delete(key);
  errors.set(key, entry);
  if (errors.size > 128) {
    const oldest = errors.keys().next().value!;
    window.clearTimeout(errors.get(oldest)?.timer);
    errors.delete(oldest);
  }
  entry.last_at = at;
  entry.count++;
  const report = () => {
    entry.timer = 0;
    const { first_at, last_at, count } = entry;
    const delta_count = count - entry.sent;
    entry.sent = count;
    push({
      ...meta, kind: "error", at: last_at, message, source, count, first_at, last_at, delta_count,
      stack: count === 1 && error instanceof Error ? error.stack?.slice(0, 6000) : undefined,
      recent_actions: inputs.filter((item, i) => item.action !== inputs[i - 1]?.action).slice(-12).map((item) => item.action),
    });
  };
  if (entry.count === 1) report();
  else if (!entry.timer) entry.timer = window.setTimeout(report, 60000);
}

// 每次激活持有独立的未结集合，同名插件换代后旧回调不能结束新操作。
export function telemetryFor(plugin_id: string): WebTelemetry & { dispose(): void } {
  const open = new Set<WebOperation>();
  const hooks = new Set<() => void>();
  let disposed = false;
  return {
    get lastInputAt() { return recent.at(-1)?.time; },
    usage(event) {
      if (disposed || supported === false) return;
      if (usageQueue.length >= 256) { usageQueue.shift(); health.dropped++; }
      usageQueue.push({ ...event, at: Date.now(), event_id: uid() });
      if (!timer) timer = window.setTimeout(flushNow, 15000);
    },
    onUsageLeave(settle) {
      hooks.add(settle);
      usageLeave.add(settle);
      return () => { hooks.delete(settle); usageLeave.delete(settle); };
    },
    begin(action, dims) {
      const id = uid(), start = performance.now(), at = Date.now();
      const info = { ...dims };
      const marks: Record<string, number> = {};
      const op: WebOperation = {
        id,
        mark(stage, extra) {
          if (!open.has(op)) return;
          marks[stage] = Math.round(performance.now() - start);
          Object.assign(info, extra);
        },
        end(outcome = "ok", extra) {
          if (!open.delete(op)) return;
          const duration = Math.round(performance.now() - start);
          if (action === "plugin.activate" && ["ok", "disposed", "cancelled"].includes(outcome)
            && duration < 100 && Number(extra?.load_ms ?? info.load_ms ?? 0) < 500) return;
          if (outcome === "ok" && action === "plugin.render"
            && duration < 50 && Number(info.load_ms ?? 0) < 50) return;
          push({ ...info, ...extra, kind: "op", at, action, op_id: id, plugin_id, duration, outcome, marks });
        },
      };
      if (!disposed) {
        open.add(op);
        const input = recent.at(-1);
        if (action.startsWith("chat.") && input && !input.op_id && start - input.time < (input.action === action ? 2000 : 100)) input.op_id = id;
      }
      return op;
    },
    track(kind, props) {
      if (!disposed) push({ at: Date.now(), ...props, plugin_id, kind });
    },
    captureError(error, ctx) {
      if (!disposed) captureError(error, { ...ctx, plugin_id });
    },
    flushNow: () => flushNow(),
    dispose() {
      for (const settle of hooks) { settle(); usageLeave.delete(settle); }
      hooks.clear();
      disposed = true;
      for (const op of open) op.end("disposed");
    },
  };
}

export function startClientDiagnostics() {
  if (started) return;
  started = true;
  window.addEventListener("error", (event) => captureError(event.error ?? event.message,
    { source: `${event.filename}:${event.lineno}:${event.colno}` }));
  window.addEventListener("unhandledrejection", (event) => captureError(event.reason));
  const settle = watchPerformance(owners, recent, record);
  const leave = () => {
    for (const finish of usageLeave) finish();
    settle();
    flushNow(true);
  };
  document.addEventListener("visibilitychange", () => { if (document.hidden) leave(); });
  window.addEventListener("pagehide", leave);
  const timeout = window.setTimeout(() => {
    supported = true;
    if (requested) flushNow();
  }, 2000);
  void fetch(ENDPOINT, { priority: "low" })
    .then((response) => response.ok ? response.json() as Promise<{ release?: string; schema_versions?: number[] }> : null)
    .then((info) => {
      if (!info) return;
      window.clearTimeout(timeout);
      if (info.release) pageContext.host_build = info.release;
      supported = info.schema_versions?.includes(2) === true;
      if (!supported || requested) flushNow();
    })
    .catch(() => undefined);
}

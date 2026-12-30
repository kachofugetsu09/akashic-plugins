import type { WebTelemetry } from "@akashic/web-ui-v1";
import type { ReplyActivity } from "./message-timeline";

/** 桌面 WebUI turn 级观测：记录无正文、有界、可关联的渲染里程碑。 */

export const WEB_TURN_TRACE_MAX_TRACKED = 64;

export const WEB_TURN_TRACE_EVENTS = [
  "webui.frame_received",
  "webui.projection_published",
  "webui.react_committed",
  "webui.next_frame_ready",
] as const;
const WEB_TURN_TRACE_MAX_RECORDS = WEB_TURN_TRACE_MAX_TRACKED * WEB_TURN_TRACE_EVENTS.length * 3;

export type WebTurnTraceEvent = (typeof WEB_TURN_TRACE_EVENTS)[number];
export type WebTurnTraceKind = "thinking" | "answer" | "terminal";

export interface WebTurnTraceRecord {
  event: WebTurnTraceEvent;
  session_id: string;
  turn_id: string;
  wall_ms: number;
  performance_ms: number;
  kind: WebTurnTraceKind;
  origin: string;
}

interface Submission {
  op_id?: string;
  submit: number;
  ack?: number;
}

interface WebTurnTraceEntry {
  handle?: string;
  message?: string;
  chars: number;
  deltas: number;
  start: number;
  progress: number;
  reported: boolean;
  submission?: Submission;
  times: Record<string, number>;
  lastRx?: number;
  gap: number;
  backlog: number;
  stall: number;
  waitingSince?: number;
  sessionId: string;
  turnId: string;
  pendingKinds: Set<WebTurnTraceKind>;
  milestones: Set<string>;
}

export type WebTurnTraceEmit = (record: WebTurnTraceRecord) => void;

export const webTurnTraceEmit: WebTurnTraceEmit = (record) => {
  console.log(`[akashic-trace] ${JSON.stringify(record)}`);
};

/** 将一个 turn 的 transport、projection 与 React 帧里程碑关联起来。 */
export class WebTurnTraceRegistry {
  private readonly entries = new Set<WebTurnTraceEntry>();
  private readonly messages = new Map<string, WebTurnTraceEntry>();
  private readonly records: WebTurnTraceRecord[] = [];
  private timer = 0;
  private telemetry?: WebTelemetry;

  constructor(private readonly emit: WebTurnTraceEmit = webTurnTraceEmit) {}

  connect(telemetry?: WebTelemetry) {
    this.leave("disposed");
    this.reset();
    this.telemetry = telemetry;
  }

  private create(sessionId: string, submission?: Submission) {
    const start = submission?.submit ?? performance.now();
    const entry: WebTurnTraceEntry = {
      sessionId, submission, turnId: "", start, progress: start, times: {}, reported: false,
      chars: 0, deltas: 0, gap: 0, backlog: 0, stall: 0, pendingKinds: new Set(), milestones: new Set(),
    };
    if (this.entries.size >= WEB_TURN_TRACE_MAX_TRACKED) this.remove(this.entries.values().next().value!);
    this.entries.add(entry);
    if (this.telemetry && !this.timer) this.timer = window.setInterval(() => this.check(), 500);
    return entry;
  }

  private remove(entry: WebTurnTraceEntry) {
    this.entries.delete(entry);
    if (entry.message) this.messages.delete(entry.message);
    if (!this.entries.size && this.timer) {
      window.clearInterval(this.timer);
      this.timer = 0;
    }
  }

  submitted(sessionId: string, submission: Submission) {
    this.create(sessionId, submission);
  }

  cancelSubmission(submission: Submission) {
    for (const entry of this.entries) {
      if (entry.submission === submission) this.abort(entry, "failed");
    }
  }

  leave(reason: string, sessionId?: string) {
    for (const entry of this.entries) {
      if (!sessionId || entry.sessionId === sessionId) this.abort(entry, reason);
    }
  }

  private abort(entry: WebTurnTraceEntry, reason: string) {
    if (entry.times.final_rx === undefined) this.report(entry, reason);
    this.remove(entry);
  }

  // 一轮回复共用 handle，工具往返只替换当前草稿 ID。旧行的提交不能替新行结算。
  preview({ session_id, handle, preview }: ReplyActivity) {
    if (!preview) return;
    const entry = this.bind(session_id, preview.message_id, handle);
    const chars = preview.thinking.length + preview.text.length;
    const deltas = preview.output_deltas ?? 0;
    if (chars === entry.chars && deltas === entry.deltas) return;
    // 同一消息重试会清空或缩短草稿，后续增长只与当前尝试比较。
    if (chars < entry.chars || deltas < entry.deltas) entry.waitingSince = undefined;
    entry.chars = chars;
    entry.deltas = deltas;
    const now = performance.now();
    if (entry.lastRx !== undefined) entry.gap = Math.max(entry.gap, now - entry.lastRx);
    entry.lastRx = entry.progress = now;
    if (preview.thinking) this.received(entry, "thinking");
    if (preview.text) this.received(entry, "answer");
    this.markProjection(preview.message_id);
  }

  output(sessionId: string, id: string, finish: string) {
    if (finish === "continue") {
      // 没有流式草稿的工具调用同样推进回合，下一段重新等待首字。
      const entry = this.bind(sessionId, id);
      this.pace(id, 0, false);
      entry.progress = performance.now();
      entry.chars = entry.deltas = 0;
      return;
    }
    this.received(this.bind(sessionId, id), "terminal");
    this.markProjection(id);
  }

  private bind(sessionId: string, id: string, handle?: string) {
    const known = this.messages.get(id);
    if (known) return known;
    const live = [...this.entries].filter((e) => e.sessionId === sessionId && e.times.final_rx === undefined);
    const entry = live.find((e) => e.handle === handle) ?? live.find((e) => !e.handle)
      ?? (!handle && live.length === 1 ? live[0] : this.create(sessionId));
    if (entry.message) {
      this.pace(entry.message, 0, false);
      this.messages.delete(entry.message);
    }
    entry.handle ??= handle;
    entry.turnId ||= handle ?? id;
    entry.message = id;
    entry.chars = entry.deltas = 0;
    this.messages.set(id, entry);
    return entry;
  }

  private received(entry: WebTurnTraceEntry, kind: WebTurnTraceKind) {
    if (this.mark(entry, "webui.frame_received", kind, "websocket")) {
      entry.times[kind === "terminal" ? "final_rx" : `first_${kind}_rx`] = performance.now();
      entry.pendingKinds.add(kind);
    }
  }

  markProjection(id: string) {
    const entry = this.messages.get(id);
    if (!entry) return;
    for (const kind of entry.pendingKinds) this.mark(entry, "webui.projection_published", kind, "stream-projection");
  }

  committed(id: string) {
    const entry = this.messages.get(id);
    if (!entry || !entry.pendingKinds.size) return;
    const kinds = [...entry.pendingKinds];
    entry.pendingKinds.clear();
    for (const kind of kinds) this.mark(entry, "webui.react_committed", kind, "message-row");
    const content = kinds.some((kind) => kind !== "thinking");
    if (content) entry.times.react_commit ??= performance.now();
    requestAnimationFrame(() => {
      if (!this.entries.has(entry)) return;
      for (const kind of kinds) this.mark(entry, "webui.next_frame_ready", kind, "requestAnimationFrame");
      if (content) entry.times.next_frame_est ??= performance.now();
      if (kinds.includes("terminal")) {
        this.pace(id, 0, false);
        entry.times.final_ready = performance.now();
        this.report(entry);
        this.remove(entry);
      }
    });
  }

  pace(id: string, backlog: number, advanced: boolean) {
    const entry = this.messages.get(id);
    if (!entry) return;
    const now = performance.now();
    this.settleBacklog(entry, now);
    entry.backlog = Math.max(entry.backlog, backlog);
    if (!backlog || document.hidden) entry.waitingSince = undefined;
    else if (advanced || entry.waitingSince === undefined) entry.waitingSince = now;
  }

  private settleBacklog(entry: WebTurnTraceEntry, now: number) {
    if (entry.waitingSince === undefined) return;
    entry.stall = Math.max(entry.stall, now - entry.waitingSince);
    if (entry.stall >= 2000) this.report(entry, "backlog");
  }

  visibility() {
    const now = performance.now();
    for (const entry of this.entries) {
      if (document.hidden) this.settleBacklog(entry, now);
      entry.waitingSince = undefined;
      entry.progress = now;
    }
  }

  private check() {
    if (document.hidden) return;
    const now = performance.now();
    for (const entry of this.entries) {
      if (entry.reported || entry.times.final_rx !== undefined) continue;
      this.settleBacklog(entry, now);
      if (now - entry.progress >= (entry.chars ? 15_000 : 30_000)) this.report(entry, "no_progress");
    }
  }

  private report(entry: WebTurnTraceEntry, reason?: string) {
    if (!this.telemetry || (reason && entry.reported)) return;
    if (reason) entry.reported = true;
    const { submission, start, times } = entry;
    if (submission) times.submit = submission.submit;
    if (submission?.ack !== undefined) times.ack = submission.ack;
    const duration = Math.round(performance.now() - start);
    this.telemetry.track(reason ? "turn_stall" : "turn_view", {
      action: "chat.turn", op_id: submission?.op_id, turn_id: entry.turnId || submission?.op_id,
      at: Date.now() - duration, duration, reason,
      ...Object.fromEntries(Object.entries(times).map(([key, time]) => [key, Math.round(time - start)])),
      max_upstream_gap_ms: Math.round(entry.gap), max_backlog_chars: entry.backlog,
      max_stall_with_backlog_ms: Math.round(entry.stall),
    });
  }

  snapshot(): readonly WebTurnTraceRecord[] {
    return [...this.records];
  }

  reset() {
    for (const entry of this.entries) this.remove(entry);
    this.records.length = 0;
  }

  private mark(
    entry: WebTurnTraceEntry,
    event: WebTurnTraceEvent,
    kind: WebTurnTraceKind,
    origin: string,
  ): boolean {
    const milestone = `${event}\u001f${kind}`;
    if (entry.milestones.has(milestone)) return false;
    entry.milestones.add(milestone);
    const record = {
      event,
      session_id: entry.sessionId,
      turn_id: entry.turnId,
      wall_ms: Date.now(),
      performance_ms: performance.now(),
      kind,
      origin,
    } satisfies WebTurnTraceRecord;
    this.records.push(record);
    if (this.records.length > WEB_TURN_TRACE_MAX_RECORDS) this.records.shift();
    this.emit(record);
    return true;
  }
}

export const webTurnTrace = new WebTurnTraceRegistry();

declare global {
  interface Window {
    __akashicWebTrace?: {
      snapshot: () => readonly WebTurnTraceRecord[];
      reset: () => void;
    };
  }
}

if (
  typeof window !== "undefined"
  && new URLSearchParams(window.location.search).get("akashic_perf") === "1"
) {
  window.__akashicWebTrace = {
    snapshot: () => webTurnTrace.snapshot(),
    reset: () => webTurnTrace.reset(),
  };
}

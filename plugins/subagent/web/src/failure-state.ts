// 共享于 chat slots（runner-ui.tsx）与右侧工作台（workbench.tsx）的子任务失败确认状态。
// 两处编译为独立 bundle，统一通过 localStorage + CustomEvent + storage 事件实时同步。

export interface FailureSubagentLike {
  job_id: string;
  label: string;
  status: string;
  active?: boolean;
  error?: string;
  fail_seq?: number;
  finished_at?: string;
}

export interface FailureRunLike {
  id: string;
  label: string;
  status: string;
  result: string;
  activities: { kind: string; text: string }[];
}

export type FailureStateKind = "active" | "superseded" | "acked";

export interface FailureEntry {
  kind: "subagent" | "external";
  id: string;
  label: string;
  detail: string;
  key: string;
  state: FailureStateKind;
}

const STORAGE_PREFIX = "akashic:subagent-acked:";
const SYNC_EVENT = "akashic:subagent-ack";
const MAX_ACKED_KEYS = 200;

function storageKey(sessionId: string): string {
  return `${STORAGE_PREFIX}${sessionId}`;
}

export function subagentFailureKey(node: FailureSubagentLike): string {
  const failSeq = typeof node.fail_seq === "number" ? node.fail_seq : 0;
  return `subagent:${node.job_id}:${failSeq}:${node.error || "执行失败"}`;
}

export function runFailureKey(run: FailureRunLike): string {
  return `external:${run.id}:${run.activities.length}:${run.result || "外部任务失败"}`;
}

export function readAckedKeys(sessionId: string | null | undefined): Set<string> {
  if (!sessionId || typeof window === "undefined") return new Set();
  try {
    const raw = window.localStorage.getItem(storageKey(sessionId));
    if (!raw) return new Set();
    const parsed: unknown = JSON.parse(raw);
    if (!Array.isArray(parsed)) return new Set();
    return new Set(parsed.filter((item): item is string => typeof item === "string" && item.length > 0));
  } catch {
    return new Set();
  }
}

function writeAckedKeys(sessionId: string | null | undefined, next: Set<string>): void {
  if (!sessionId || typeof window === "undefined") return;
  try {
    const items = Array.from(next);
    const trimmed = items.length > MAX_ACKED_KEYS ? items.slice(-MAX_ACKED_KEYS) : items;
    window.localStorage.setItem(storageKey(sessionId), JSON.stringify(trimmed));
  } catch {
    // 忽略隐私模式或配额受限下的存储异常，仍派发内存同步事件。
  }
  try {
    window.dispatchEvent(new CustomEvent(SYNC_EVENT, { detail: { sessionId } }));
  } catch {
    // 忽略非标准 DOM 环境。
  }
}

export function ackFailures(sessionId: string | null | undefined, keys: Iterable<string>): void {
  if (!sessionId) return;
  const next = readAckedKeys(sessionId);
  let changed = false;
  for (const key of keys) {
    if (key && !next.has(key)) {
      next.add(key);
      changed = true;
    }
  }
  if (changed) writeAckedKeys(sessionId, next);
}

export function unackFailure(sessionId: string | null | undefined, key: string): void {
  if (!sessionId || !key) return;
  const next = readAckedKeys(sessionId);
  if (next.delete(key)) writeAckedKeys(sessionId, next);
}

export function subscribeFailureAck(sessionId: string | null | undefined, listener: () => void): () => void {
  if (!sessionId || typeof window === "undefined") return () => {};
  const expectedKey = storageKey(sessionId);
  const onCustom = (event: Event) => {
    const detail = (event as CustomEvent<{ sessionId?: string }>).detail;
    if (!detail?.sessionId || detail.sessionId === sessionId) listener();
  };
  const onStorage = (event: StorageEvent) => {
    if (event.key === expectedKey || event.key === null) listener();
  };
  window.addEventListener(SYNC_EVENT, onCustom);
  window.addEventListener("storage", onStorage);
  return () => {
    window.removeEventListener(SYNC_EVENT, onCustom);
    window.removeEventListener("storage", onStorage);
  };
}

function parseTime(value: string | undefined): number {
  if (!value) return Number.NaN;
  return Date.parse(value);
}

// 仅当同名子任务在更晚时间完成时才自动视为“已重跑”，避免误吞不同任务名的真实失败。
export function isSupersededSubagent(node: FailureSubagentLike, subagents: readonly FailureSubagentLike[]): boolean {
  if (node.status !== "failed") return false;
  const targetLabel = node.label.trim();
  if (!targetLabel) return false;
  const failedAt = parseTime(node.finished_at);
  if (!Number.isFinite(failedAt)) return false;
  return subagents.some((other) => {
    if (other.job_id === node.job_id || other.status !== "completed") return false;
    if (other.label.trim() !== targetLabel) return false;
    const doneAt = parseTime(other.finished_at);
    return Number.isFinite(doneAt) && doneAt > failedAt;
  });
}

export function classifySubagentFailure(
  node: FailureSubagentLike,
  subagents: readonly FailureSubagentLike[],
  ackedKeys: ReadonlySet<string>,
): FailureStateKind | null {
  if (node.status !== "failed") return null;
  if (isSupersededSubagent(node, subagents)) return "superseded";
  if (ackedKeys.has(subagentFailureKey(node))) return "acked";
  return "active";
}

export function classifyRunFailure(
  run: FailureRunLike,
  ackedKeys: ReadonlySet<string>,
): FailureStateKind | null {
  if (run.status !== "failed") return null;
  if (ackedKeys.has(runFailureKey(run))) return "acked";
  return "active";
}

export function collectFailures(
  subagents: readonly FailureSubagentLike[],
  runs: readonly FailureRunLike[],
  ackedKeys: ReadonlySet<string>,
): FailureEntry[] {
  const entries: FailureEntry[] = [];
  for (const s of subagents) {
    const state = classifySubagentFailure(s, subagents, ackedKeys);
    if (!state) continue;
    entries.push({
      kind: "subagent",
      id: s.job_id,
      label: s.label,
      detail: s.error || "执行失败",
      key: subagentFailureKey(s),
      state,
    });
  }
  for (const r of runs) {
    const state = classifyRunFailure(r, ackedKeys);
    if (!state) continue;
    entries.push({
      kind: "external",
      id: r.id,
      label: r.label,
      detail: r.result || "外部任务失败",
      key: runFailureKey(r),
      state,
    });
  }
  return entries;
}

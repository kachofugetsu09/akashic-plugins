// 后台任务已阅与清空状态：按会话持久化到 localStorage，并通过 CustomEvent / storage 事件跨标签页实时同步。
// 若受限环境禁用了 localStorage，退回模块内内存兜底，确保当前页交互仍然即时生效。

export type JobFailureStatus = "running" | "stopping" | "completed" | "failed" | "timeout" | "killed";

export interface FailureJobLike {
  id: string;
  kind: string;
  label: string;
  status: JobFailureStatus;
  detail: string;
  started_at: number;
  finished_at: number | null;
}

export type JobFailureState = "active" | "superseded" | "acked";

export interface JobsPrefs {
  acked: Set<string>;
  cleared: Set<string>;
}

const ACK_PREFIX = "akashic:jobs-acked:";
const CLEAR_PREFIX = "akashic:jobs-cleared:";
const SYNC_EVENT = "akashic:jobs-prefs";
const MAX_KEYS = 200;

const memoryFallback = new Map<string, string[]>();

export function isFailureJob(job: Pick<FailureJobLike, "status">): boolean {
  return job.status === "failed" || job.status === "timeout";
}

export function jobFailureKey(job: FailureJobLike): string {
  const stamp = job.finished_at ?? job.started_at;
  return `${job.id}:${job.status}:${stamp}:${job.detail}`;
}

export function jobClearKey(job: Pick<FailureJobLike, "id" | "started_at" | "finished_at">): string {
  return `${job.id}:${job.finished_at ?? job.started_at}`;
}

function readSet(storageKey: string): Set<string> {
  if (typeof window === "undefined") return new Set();
  try {
    const raw = window.localStorage.getItem(storageKey);
    if (raw !== null) {
      const parsed: unknown = JSON.parse(raw);
      if (Array.isArray(parsed)) {
        return new Set(parsed.filter((item): item is string => typeof item === "string" && item.length > 0));
      }
      return new Set();
    }
  } catch {
    const cached = memoryFallback.get(storageKey);
    return cached ? new Set(cached) : new Set();
  }
  const cached = memoryFallback.get(storageKey);
  return cached ? new Set(cached) : new Set();
}

function writeSet(sessionId: string, storageKey: string, next: Set<string>): void {
  if (typeof window === "undefined") return;
  const items = Array.from(next);
  const trimmed = items.length > MAX_KEYS ? items.slice(-MAX_KEYS) : items;
  memoryFallback.set(storageKey, trimmed);
  try {
    window.localStorage.setItem(storageKey, JSON.stringify(trimmed));
  } catch {
    // 忽略隐私模式或配额受限导致的异常，memoryFallback 与内存同步事件仍保证本页可用。
  }
  try {
    window.dispatchEvent(new CustomEvent(SYNC_EVENT, { detail: { sessionId } }));
  } catch {
    // 忽略非标准 DOM 环境。
  }
}

export function readJobsPrefs(sessionId: string | null | undefined): JobsPrefs {
  if (!sessionId) return { acked: new Set(), cleared: new Set() };
  return {
    acked: readSet(`${ACK_PREFIX}${sessionId}`),
    cleared: readSet(`${CLEAR_PREFIX}${sessionId}`),
  };
}

export function ackJobs(sessionId: string | null | undefined, keys: Iterable<string>): JobsPrefs {
  if (!sessionId) return { acked: new Set(), cleared: new Set() };
  const ackKey = `${ACK_PREFIX}${sessionId}`;
  const nextAcked = readSet(ackKey);
  let changed = false;
  for (const key of keys) {
    if (key && !nextAcked.has(key)) {
      nextAcked.add(key);
      changed = true;
    }
  }
  if (changed) writeSet(sessionId, ackKey, nextAcked);
  return { acked: nextAcked, cleared: readSet(`${CLEAR_PREFIX}${sessionId}`) };
}

export function unackJob(sessionId: string | null | undefined, key: string): JobsPrefs {
  if (!sessionId) return { acked: new Set(), cleared: new Set() };
  const ackKey = `${ACK_PREFIX}${sessionId}`;
  const nextAcked = readSet(ackKey);
  if (key && nextAcked.delete(key)) writeSet(sessionId, ackKey, nextAcked);
  return { acked: nextAcked, cleared: readSet(`${CLEAR_PREFIX}${sessionId}`) };
}

export function clearJobs(sessionId: string | null | undefined, keys: Iterable<string>): JobsPrefs {
  if (!sessionId) return { acked: new Set(), cleared: new Set() };
  const clearKey = `${CLEAR_PREFIX}${sessionId}`;
  const nextCleared = readSet(clearKey);
  let changed = false;
  for (const key of keys) {
    if (key && !nextCleared.has(key)) {
      nextCleared.add(key);
      changed = true;
    }
  }
  if (changed) writeSet(sessionId, clearKey, nextCleared);
  return { acked: readSet(`${ACK_PREFIX}${sessionId}`), cleared: nextCleared };
}

export function subscribeJobsPrefs(sessionId: string | null | undefined, listener: () => void): () => void {
  if (!sessionId || typeof window === "undefined") return () => {};
  const ackKey = `${ACK_PREFIX}${sessionId}`;
  const clearKey = `${CLEAR_PREFIX}${sessionId}`;
  const onCustom = (event: Event) => {
    const detail = (event as CustomEvent<{ sessionId?: string }>).detail;
    if (!detail?.sessionId || detail.sessionId === sessionId) listener();
  };
  const onStorage = (event: StorageEvent) => {
    if (event.key === ackKey || event.key === clearKey || event.key === null) listener();
  };
  window.addEventListener(SYNC_EVENT, onCustom);
  window.addEventListener("storage", onStorage);
  return () => {
    window.removeEventListener(SYNC_EVENT, onCustom);
    window.removeEventListener("storage", onStorage);
  };
}

// 仅当同类型、同名任务在更晚时间完成时才自动视为“已重跑”，避免误吞不同任务的真实失败。
export function isSupersededJob(job: FailureJobLike, jobs: readonly FailureJobLike[]): boolean {
  if (!isFailureJob(job)) return false;
  const targetKind = job.kind.trim();
  const targetLabel = job.label.trim();
  if (!targetKind || !targetLabel) return false;
  const failedAt = job.finished_at ?? job.started_at;
  return jobs.some((other) => {
    if (other.id === job.id || other.status !== "completed") return false;
    if (other.kind.trim() !== targetKind || other.label.trim() !== targetLabel) return false;
    const doneAt = other.finished_at ?? other.started_at;
    return doneAt > failedAt;
  });
}

export function classifyJobFailure(
  job: FailureJobLike,
  jobs: readonly FailureJobLike[],
  ackedKeys: ReadonlySet<string>,
): JobFailureState | null {
  if (!isFailureJob(job)) return null;
  if (isSupersededJob(job, jobs)) return "superseded";
  if (ackedKeys.has(jobFailureKey(job))) return "acked";
  return "active";
}

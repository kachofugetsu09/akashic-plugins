import { useEffect, useMemo, useState } from "react";
import { ChevronDown, Square } from "lucide-react";
import { render, type PluginUiContext, type PluginUiDefinition } from "@akashic/chat-ui-v1";
import { ICONS, useValue, valueStore, type ValueStore } from "@akashic/plugin-kit/meta-store";
import {
  ackJobs,
  classifyJobFailure,
  clearJobs,
  jobClearKey,
  jobFailureKey,
  readJobsPrefs,
  subscribeJobsPrefs,
  unackJob,
  type JobFailureState,
  type JobFailureStatus,
} from "./failure-state";
import "./plugin-ui.css";

export type JobStatus = JobFailureStatus;

/** 后台任务只读镜像的一行；时间为 epoch 毫秒。 */
export interface JobView {
  id: string;
  kind: string;
  label: string;
  status: JobStatus;
  detail: string;
  started_at: number;
  finished_at: number | null;
  stoppable: boolean;
}

const STATUS_LABEL: Record<JobStatus, string> = {
  running: "运行中",
  stopping: "正在停止",
  completed: "已完成",
  failed: "失败",
  timeout: "超时",
  killed: "已停止",
};

const isJob = (value: unknown): value is JobView => {
  if (typeof value !== "object" || value === null || Array.isArray(value)) return false;
  const row = value as Record<string, unknown>;
  return typeof row.id === "string" && row.id.length > 0
    && typeof row.kind === "string" && typeof row.label === "string" && typeof row.detail === "string"
    && typeof row.status === "string" && row.status in STATUS_LABEL
    && Number.isSafeInteger(row.started_at)
    && (row.finished_at === null || Number.isSafeInteger(row.finished_at))
    && typeof row.stoppable === "boolean";
};

function formatDuration(elapsedMs: number): string {
  const total = Math.max(0, Math.floor(elapsedMs / 1000));
  const hours = Math.floor(total / 3600);
  const minutes = Math.floor(total / 60) % 60;
  if (hours > 0) return `${hours} 小时 ${minutes} 分`;
  if (minutes > 0) return `${minutes} 分 ${total % 60} 秒`;
  return `${total} 秒`;
}

const isLive = (job: JobView) => job.status === "running" || job.status === "stopping";

// 运行中按开始时间升序，已结束按结束时间倒序。
function ordered(jobs: readonly JobView[]): JobView[] {
  return [...jobs].sort((left, right) => {
    const live = isLive(left);
    if (live !== isLive(right)) return live ? -1 : 1;
    if (live) return left.started_at - right.started_at;
    return (right.finished_at ?? right.started_at) - (left.finished_at ?? left.started_at);
  });
}

type StopPhase = "idle" | "armed" | "pending" | "failed";

// 两击停止：首击武装、3 秒内再点确认；受理后保持等待，直到 session.jobs 帧把行改成"正在停止"而移除按钮。
function StopButton({ job, onStop }: { job: JobView; onStop: (jobId: string) => Promise<boolean> }) {
  const [phase, setPhase] = useState<StopPhase>("idle");
  useEffect(() => {
    if (phase !== "armed" && phase !== "failed") return;
    const timer = window.setTimeout(() => setPhase("idle"), phase === "armed" ? 3000 : 4000);
    return () => window.clearTimeout(timer);
  }, [phase]);
  const label = phase === "armed" ? "再点一次确认停止" : phase === "failed" ? "停止失败，任务可能已结束" : `停止任务 ${job.label}`;
  return <button type="button" className="job-list__stop" data-phase={phase} disabled={phase === "pending"}
    aria-label={label} title={label}
    onClick={() => {
      if (phase !== "armed") {
        setPhase("armed");
        return;
      }
      setPhase("pending");
      void onStop(job.id).then((accepted) => { if (!accepted) setPhase("failed"); });
    }}>
    <Square size={10} aria-hidden="true" />
    {phase === "armed" ? <span>确认停止</span> : null}
  </button>;
}

function JobRow({ job, now, failState, onStop, onAck, onUnack }: {
  job: JobView;
  now: number;
  failState: JobFailureState | null;
  onStop: (jobId: string) => Promise<boolean>;
  onAck: (key: string) => void;
  onUnack: (key: string) => void;
}) {
  const running = isLive(job);
  const duration = formatDuration((running ? now : job.finished_at ?? job.started_at) - job.started_at);
  const stateLabel = failState === "superseded"
    ? `${STATUS_LABEL[job.status]} · 已重跑`
    : failState === "acked"
      ? `${STATUS_LABEL[job.status]} · 已阅`
      : STATUS_LABEL[job.status];
  // 正常完成只说状态；失败、超时、停止时附上 detail 便于判断原因。
  const note = job.status === "completed" || !job.detail ? stateLabel : `${stateLabel} · ${job.detail}`;
  const stoppable = job.status === "running" && job.stoppable;
  const ackable = !running && (failState === "active" || failState === "acked");
  const failKey = ackable ? jobFailureKey(job) : "";
  return <li className="job-list__row" data-status={job.status} data-fail-state={failState ?? undefined}
    data-stoppable={stoppable || undefined} data-ackable={ackable || undefined}>
    <span className="job-list__dot" data-status={job.status} aria-hidden="true" />
    <span className="job-list__label" title={job.label}>{job.label}</span>
    <span className="job-list__duration" title={running ? `已运行 ${duration}` : `耗时 ${duration}`}>{duration}</span>
    <span className="job-list__meta" title={note}>{job.kind} · {note}</span>
    {stoppable ? <StopButton job={job} onStop={onStop} /> : ackable ? (
      <button type="button" className="job-list__ack" data-state={failState}
        aria-label={failState === "active" ? `将 ${job.label} 标为已阅` : `恢复 ${job.label} 的失败提醒`}
        title={failState === "active" ? "标为已阅" : "恢复失败提醒"}
        onClick={() => (failState === "active" ? onAck(failKey) : onUnack(failKey))}>
        {failState === "active" ? "知道了" : "恢复"}
      </button>
    ) : null}
  </li>;
}

// 面板分"进行中 / 已结束"两组：有任务运行时已结束组默认折叠；已阅只消退提醒不删历史；清空隐藏本页已有的结束行。
function JobPanel({ live, settled, allJobs, acked, now, settledOpen, onToggleSettled, onAck, onUnack, onAckAll, onClear, onStop }: {
  onStop: (jobId: string) => Promise<boolean>;
  live: readonly JobView[];
  settled: readonly JobView[];
  allJobs: readonly JobView[];
  acked: ReadonlySet<string>;
  now: number;
  settledOpen: boolean;
  onToggleSettled: () => void;
  onAck: (key: string) => void;
  onUnack: (key: string) => void;
  onAckAll: (keys: readonly string[]) => void;
  onClear: () => void;
}) {
  const activeFailKeys = useMemo(
    () => settled
      .filter((job) => classifyJobFailure(job, allJobs, acked) === "active")
      .map(jobFailureKey),
    [settled, allJobs, acked],
  );
  return <div className="job-list__panel" role="group" aria-label="后台任务">
    {live.length ? <>
      <p className="job-list__section" aria-hidden="true">进行中</p>
      <ul>{live.map((job) => <JobRow key={job.id} job={job} now={now} failState={null} onStop={onStop} onAck={onAck} onUnack={onUnack} />)}</ul>
    </> : null}
    {settled.length ? <>
      <div className="job-list__section">
        <button type="button" className="job-list__fold" aria-expanded={settledOpen} onClick={onToggleSettled}>
          <ChevronDown size={12} aria-hidden="true" />已结束 {settled.length}
        </button>
        <span className="job-list__section-actions">
          {activeFailKeys.length > 0 ? (
            <button type="button" className="job-list__ack-all" onClick={() => onAckAll(activeFailKeys)}>全部已阅</button>
          ) : null}
          <button type="button" className="job-list__clear" onClick={onClear}>清空</button>
        </span>
      </div>
      {settledOpen ? <ul>{settled.map((job) => (
        <JobRow key={job.id} job={job} now={now} failState={classifyJobFailure(job, allJobs, acked)}
          onStop={onStop} onAck={onAck} onUnack={onUnack} />
      ))}</ul> : null}
    </> : null}
  </div>;
}

interface JobsView { jobs: readonly JobView[]; acked: ReadonlySet<string>; cleared: ReadonlySet<string> }

// 会话信息面板里的任务列表：有任务运行时已结束组默认折叠，时钟只在有运行中任务时走动。
// 已阅与清空按会话持久化在浏览器本地，并跨标签页同步。
function JobsDetail({ store, onStop, onAck, onUnack, onAckAll, onClear }: {
  store: ValueStore<JobsView>;
  onStop: (jobId: string) => Promise<boolean>;
  onAck: (key: string) => void;
  onUnack: (key: string) => void;
  onAckAll: (keys: readonly string[]) => void;
  onClear: (keys: readonly string[]) => void;
}) {
  const { jobs, acked, cleared } = useValue(store);
  const [now, setNow] = useState(() => Date.now());
  const [settledOpen, setSettledOpen] = useState<boolean | undefined>(undefined);
  const rows = useMemo(() => ordered(jobs), [jobs]);
  const live = useMemo(() => rows.filter(isLive), [rows]);
  const settled = useMemo(() => rows.filter((job) => !isLive(job) && !cleared.has(jobClearKey(job))), [rows, cleared]);
  useEffect(() => {
    if (live.length === 0) return;
    setNow(Date.now());
    const timer = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, [live.length]);
  if (live.length + settled.length === 0) return <p className="job-list__empty">没有后台任务。</p>;
  return <JobPanel live={live} settled={settled} allJobs={rows} acked={acked} now={now}
    onStop={onStop} onAck={onAck} onUnack={onUnack} onAckAll={onAckAll}
    settledOpen={settledOpen ?? live.length === 0}
    onToggleSettled={() => setSettledOpen(!(settledOpen ?? live.length === 0))}
    onClear={() => onClear(settled.map(jobClearKey))} />;
}

// 说明行上的一项：有任务在跑时是进行中；最近结束的失败/超时且未被重跑或已阅时才需要注意；其余收归面板。
function jobsItem(
  visibleJobs: readonly JobView[],
  allJobs: readonly JobView[],
  acked: ReadonlySet<string>,
  detail: (host: HTMLElement) => () => void,
) {
  const rows = ordered(visibleJobs);
  const live = rows.filter(isLive).length;
  const settled = rows.filter((job) => !isLive(job));
  const latest = settled[0];
  const latestState = latest ? classifyJobFailure(latest, allJobs, acked) : null;
  const failed = !live && latest !== undefined && latestState === "active";
  const supersededCount = settled.filter((job) => classifyJobFailure(job, allJobs, acked) === "superseded").length;
  const ackedCount = settled.filter((job) => classifyJobFailure(job, allJobs, acked) === "acked").length;
  const value = live
    ? `${live} 个运行中`
    : failed
      ? latest.label
      : [
        supersededCount ? `${supersededCount} 已重跑` : "",
        ackedCount ? `${ackedCount} 已阅` : "",
        `${settled.length} 个已结束`,
      ].filter(Boolean).join(" · ");
  return {
    id: "jobs", scope: "session" as const, label: "后台任务", iconSvg: ICONS.terminal, detail,
    tone: live ? "live" as const : failed ? "alert" as const : "info" as const,
    text: live ? `${live} 个后台任务在跑` : failed ? `后台任务${STATUS_LABEL[latest.status]}` : undefined,
    value,
  };
}

const NO_JOBS: readonly JobView[] = [];

// 会话任务镜像来自本插件后端的 follow 推送；null（断线、插件换代）即旧镜像失效，按空列表处理。
// 不渲染界面：只往标题下的说明行登记一项，列表在宿主的会话信息面板里展开。
function SessionJobs({ context }: { context: PluginUiContext<"header.meta"> }) {
  const store = useMemo(() => {
    const prefs = readJobsPrefs(context.sessionId);
    return valueStore<JobsView>({ jobs: NO_JOBS, acked: prefs.acked, cleared: prefs.cleared });
  }, [context.sessionId]);
  useEffect(() => {
    // 停止只回答是否受理；行状态由推送的快照收敛（停止中 → 已停止）。
    const stop = async (jobId: string) => {
      try { return (await context.query("job.stop", { job_id: jobId }, { cache: "none" })).accepted === true; }
      catch { return false; }
    };
    const update = (next: JobsView) => {
      store.set(next);
      const visible = next.jobs.filter((job) => isLive(job) || !next.cleared.has(jobClearKey(job)));
      const detail = (host: HTMLElement) => render(host, <JobsDetail store={store} onStop={stop}
        onAck={(key) => { ackJobs(context.sessionId, [key]); }}
        onUnack={(key) => { unackJob(context.sessionId, key); }}
        onAckAll={(keys) => { ackJobs(context.sessionId, keys); }}
        onClear={(keys) => { clearJobs(context.sessionId, keys); }} />);
      context.meta.publish(visible.length ? [jobsItem(visible, next.jobs, next.acked, detail)] : []);
    };
    const initialPrefs = readJobsPrefs(context.sessionId);
    update({ jobs: store.get().jobs, acked: initialPrefs.acked, cleared: initialPrefs.cleared });
    const offSub = context.subscribe((value) => {
      const rows = value?.jobs;
      update({ ...store.get(), jobs: Array.isArray(rows) && rows.every(isJob) ? rows : NO_JOBS });
    });
    const offPrefs = subscribeJobsPrefs(context.sessionId, () => {
      const prefs = readJobsPrefs(context.sessionId);
      update({ ...store.get(), acked: prefs.acked, cleared: prefs.cleared });
    });
    return () => {
      offSub();
      offPrefs();
    };
  }, [context, store]);
  return null;
}

const definition: PluginUiDefinition = {
  slots: { "header.meta": { mount: (host, context) => render(host, <SessionJobs context={context} />) } },
};
export default definition;

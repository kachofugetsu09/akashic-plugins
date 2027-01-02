/** Herdr 空间页面入口：尾优先零跳变会话缓存、逐窗格 WS 增量流、原生 $/\/@ 补全、共享全装模型胶囊与 ⌘F 查找。 */
import { memo, useCallback, useEffect, useMemo, useRef, useState, useSyncExternalStore, type ReactNode } from "react";
import { createRoot } from "react-dom/client";
import type { WebHostContextV1, WebUiDisposer } from "@akashic/web-ui-v1";
import "./style.css";
import { HerdrApi, machineImagePath } from "./api";
import { bindSpaceFactories, SpaceFactories, useSpaceFactories } from "./factories";
import type { ConversationSurfaceState, HistoryRequest, SurfaceSuggestProvider } from "@akashic/conversation-ui-v1";
import type { SpaceHeaderActionItem } from "@akashic/space-ui-v1";
import { ApprovalCard, ChangedFilesBar, HerdrImage, HerdrVisualCard, PendingModelBanner, PendingPermissionBanner } from "./chat-view";
import { extractChangedFiles, extractTurnAnchors, toTimeline } from "./timeline";
import {
  catalogProblem,
  selectMachine,
  HerdrPaneModel,
  HerdrTools,
  permissionLabel,
  resolvePermissionForRunner,
  runnerDisplayName,
  type NewSessionSelection,
} from "./composer";
import { MachineManagerDialog, NewProjectDialog } from "./machine-dialog";
import { HERDR_ICON_SVG, HerdrSidebar } from "./sidebar";
import {
  defaultWorkbenchLayout,
  isWorkbenchToolVisible,
  openWorkbenchTool,
  readWorkbenchLayout,
  saveWorkbenchLayout,
  type CoreWorkbenchTabId,
  type WorkbenchLayout,
} from "./workbench-layout";
import { HerdrWorkbench, WORKBENCH_TOGGLE_SVG } from "./workbench";
import type {
  ArchivedSessionItem,
  BlockedApproval,
  ChatItem,
  CommandItem,
  FleetSnapshot,
  HerdrCapabilities,
  HerdrMachineMeta,
  HerdrProjectMeta,
  HerdrSessionMeta,
  ModelCatalog,
  PendingModelSwitch,
  PrInfo,
  RailActionLike,
  SessionSettings,
  SpacesControl,
  SpaceStatus,
} from "./types";

// 非安全上下文（如局域网裸 HTTP）没有 crypto.randomUUID，回落 getRandomValues 生成本地唯一 ID。
function createLocalId(): string {
  const source = globalThis.crypto;
  if (typeof source?.randomUUID === "function") return source.randomUUID();
  const bytes = new Uint8Array(16);
  if (typeof source?.getRandomValues === "function") {
    source.getRandomValues(bytes);
  } else {
    for (let i = 0; i < bytes.length; i += 1) bytes[i] = Math.floor(Math.random() * 256);
  }
  bytes[6] = (bytes[6] & 0x0f) | 0x40;
  bytes[8] = (bytes[8] & 0x3f) | 0x80;
  const hex = Array.from(bytes, (b) => b.toString(16).padStart(2, "0"));
  return `${hex.slice(0, 4).join("")}-${hex.slice(4, 6).join("")}-${hex.slice(6, 8).join("")}-${hex.slice(8, 10).join("")}-${hex.slice(10).join("")}`;
}

function timeOfDayGreeting(): string {
  const hour = new Date().getHours();
  if (hour < 5) return "夜深了";
  if (hour < 11) return "早上好";
  if (hour < 14) return "中午好";
  if (hour < 18) return "下午好";
  return "晚上好";
}

const SharedConversation = memo(function SharedConversation({
  state,
  navigation,
  buildHeaderActions,
  compact,
  collapsed,
}: {
  state: ConversationSurfaceState;
  navigation?: ReactNode;
  buildHeaderActions: (compact: boolean, collapsed: boolean) => ReactNode;
  compact: boolean;
  collapsed: boolean;
}) {
  const { ConversationContent } = useSpaceFactories();
  const mergedState = useMemo(
    () => ({
      ...state,
      ...(navigation !== undefined ? { navigation } : {}),
      headerActions: buildHeaderActions(compact, collapsed),
    }),
    [state, navigation, buildHeaderActions, compact, collapsed],
  );
  return <div className="herdr-stage" data-space-region="main">
    <ConversationContent state={mergedState} />
  </div>;
});

interface ShellPropsLike {
  railActions?: readonly RailActionLike[];
  spaces?: SpacesControl;
}

class StatusBus {
  private current: SpaceStatus = {};
  private listeners = new Set<(s: SpaceStatus) => void>();

  private inflight: Promise<void> | null = null;
  private queued: { force: boolean; done: Promise<void> } | null = null;
  private request?: AbortController;
  private disposed = false;
  onFleet?: (snap: FleetSnapshot) => void;

  constructor(private api: HerdrApi) {}

  // 徽标、空间和事件流共用一次读取。读取中的变更合并为一次追读，定时对账不排队。
  poll = () => {
    if (!this.inflight && !document.hidden) void this.refresh();
  };

  refresh = (force = false): Promise<void> => {
    if (this.disposed || document.hidden) return Promise.resolve();
    // 在途期间到达的调用只等待下一轮。再晚到的事件不能延长这批调用的等待时间。
    if (this.queued) {
      this.queued.force ||= force;
      return this.queued.done;
    }
    if (this.inflight) {
      const next = {
        force,
        done: this.inflight.then((): Promise<void> => {
          this.queued = null;
          return this.refresh(next.force);
        }),
      };
      this.queued = next;
      return next.done;
    }
    this.inflight = this.read(force).finally(() => { this.inflight = null; });
    return this.inflight;
  };

  dispose() {
    this.disposed = true;
    this.request?.abort();
    this.listeners.clear();
  }

  private async read(force: boolean) {
    const request = new AbortController();
    this.request = request;
    const timeout = window.setTimeout(() => request.abort(), 15_000);
    try {
      const snap = await this.api.fleet(force, request.signal);
      if (request.signal.aborted || document.hidden) return;
      this.publish({
        alert: snap.blocked_count > 0,
        live: snap.working_count > 0,
        summary: snap.blocked_count > 0 ? `${snap.blocked_count} 待确认`
          : snap.working_count > 0 ? `${snap.working_count} 运行中` : undefined,
      });
      this.onFleet?.(snap);
    } catch {
      // 离线或超时维持现有视图，由下次事件/刷新恢复。
    } finally {
      window.clearTimeout(timeout);
      this.request = undefined;
    }
  }

  publish(next: SpaceStatus) {
    if (
      next.alert === this.current.alert &&
      next.live === this.current.live &&
      next.summary === this.current.summary
    ) {
      return;
    }
    this.current = next;
    for (const fn of this.listeners) fn(next);
  }

  subscribe = (fn: (s: SpaceStatus) => void): WebUiDisposer => {
    this.listeners.add(fn);
    fn(this.current);
    return () => this.listeners.delete(fn);
  };
}

interface ActivePaneRef {
  machineId: string;
  workspaceId: string;
  paneId: string;
}

const EMPTY_ITEMS: ChatItem[] = [];

interface PaneCacheEntry {
  cursor?: string;
  items: ChatItem[];
  startOffset: number;
  endOffset: number;
  hasOlder: boolean;
  transcriptPath: string | null;
  status: string;
  approval: BlockedApproval | null;
  settings?: SessionSettings;
  pendingModel?: PendingModelSwitch | null;
  pendingPermission?: string | null;
}

// When a call spans the hard history boundary its output arrives alone.
// Once both halves are visible, retain the original call's identity and slot.
function pairResults(items: ChatItem[]): ChatItem[] {
  const calls = new Map<string, number>();
  const paired = new Set<ChatItem>();
  items.forEach((item, index) => {
    const tool = item.tool;
    if (!tool) return;
    if (!item.orphan) {
      calls.set(tool.id, index);
      return;
    }
    const slot = calls.get(tool.id);
    if (slot === undefined) return;
    const call = items[slot];
    if (!call.tool) return;
    paired.add(item);
    if (call.tool.done) return;
    const detail = call.call_offset !== undefined && item.result_offset !== undefined
      ? [call.call_offset, item.result_offset] as const : undefined;
    items[slot] = { ...call, detail, tool: { ...call.tool, done: tool.done, result: tool.result, is_error: tool.is_error } };
  });
  return paired.size ? items.filter((item) => !paired.has(item)) : items;
}

function mergeChatItems(prev: ChatItem[], incoming: readonly ChatItem[], prepend = false): ChatItem[] {
  if (!incoming.length) return prev;
  if (prepend) {
    const seen = new Set(prev.map((x) => x.id));
    const freshOlder = incoming.filter((x) => {
      if (seen.has(x.id)) return false;
      seen.add(x.id);
      return true;
    });
    if (!freshOlder.length) return prev;
    return pairResults([...freshOlder, ...(prev[0]?.history_gap ? prev.slice(1) : prev)]);
  }
  const next = [...prev];
  const indexById = new Map<string, number>();
  next.forEach((existing, idx) => indexById.set(existing.id, idx));
  for (const item of incoming) {
    const found = indexById.get(item.id);
    if (found !== undefined) {
      next[found] = item;
    } else {
      indexById.set(item.id, next.length);
      next.push(item);
    }
  }
  return incoming.some((item) => item.orphan) ? pairResults(next) : next;
}

function fleetSignature(snap: FleetSnapshot): string {
  return JSON.stringify(snap);
}

function HerdrSpaceApp({
  api,
  statusBus,
  railActions,
  spaces,
}: {
  api: HerdrApi;
  statusBus: StatusBus;
  railActions: readonly RailActionLike[];
  spaces?: SpacesControl;
}) {
  const { ChatSpaceShell, SpaceHeaderActions } = useSpaceFactories();
  const [fleet, setFleet] = useState<FleetSnapshot | null>(null);
  const [active, setActive] = useState<ActivePaneRef | null>(null);
  const [transcript, setTranscript] = useState<{ key: string; items: ChatItem[] } | null>(null);
  const [hasOlder, setHasOlder] = useState(false);
  const [loadingOlder, setLoadingOlder] = useState(false);
  const [approval, setApproval] = useState<BlockedApproval | null>(null);
  const [pendingModel, setPendingModel] = useState<PendingModelSwitch | null>(null);
  const [pendingPermission, setPendingPermission] = useState<string | null>(null);
  const [catalogMap, setCatalogMap] = useState<Record<string, ModelCatalog>>({});
  const [catalogGeneration, setCatalogGeneration] = useState(0);
  const forceCatalogRefreshRef = useRef(false);
  const [optimistic, setOptimistic] = useState<{ target: string; item: ChatItem; knownIds: Set<string> } | null>(null);
  const [readState, setReadState] = useState<"loading" | "ready" | "unavailable">("loading");
  const [paneStatus, setPaneStatus] = useState("idle");
  const [busySend, setBusySend] = useState(false);
  const [stopping, setStopping] = useState(false);
  const [busyAnswer, setBusyAnswer] = useState(false);
  const [machinesModalOpen, setMachinesModalOpen] = useState(false);
  const [newProjectMachine, setNewProjectMachine] = useState<HerdrMachineMeta | null>(null);
  const [actionErr, setActionErr] = useState("");
  const [previewLightbox, setPreviewLightbox] = useState<{ url: string; revokeOnClose: boolean } | null>(null);
  const openLightbox = useCallback((url: string, revokeOnClose = false) => {
    setPreviewLightbox((prev) => {
      if (prev?.revokeOnClose && prev.url !== url) URL.revokeObjectURL(prev.url);
      return url ? { url, revokeOnClose } : null;
    });
  }, []);
  const closeLightbox = useCallback(() => {
    setPreviewLightbox((prev) => {
      if (prev?.revokeOnClose) URL.revokeObjectURL(prev.url);
      return null;
    });
  }, []);
  useEffect(() => {
    return () => {
      setPreviewLightbox((prev) => {
        if (prev?.revokeOnClose) URL.revokeObjectURL(prev.url);
        return null;
      });
    };
  }, []);
  const [paneSettings, setPaneSettings] = useState<Record<string, SessionSettings>>({});
  const [changes, setChanges] = useState<Record<string, "model" | "permission" | "speed">>({});
  const [workbenchLayoutsByKey, setWorkbenchLayoutsByKey] = useState<Record<string, WorkbenchLayout>>({});
  const [workbenchNarrow, setWorkbenchNarrow] = useState(false);
  const [designAttention, setDesignAttention] = useState(false);
  const [caps, setCaps] = useState<HerdrCapabilities>({ visuals: false, design: false });
  const revealedDesignTurnsRef = useRef(new Set<string>());
  const [focusFile, setFocusFile] = useState<string | null>(null);
  const [focusDiffFile, setFocusDiffFile] = useState<string | null>(null);
  const [findOpen, setFindOpen] = useState(false);
  const workspaceRef = useRef<HTMLDivElement>(null);
  const [prMap, setPrMap] = useState<Record<string, readonly PrInfo[]>>({});
  const [archivedItems, setArchivedItems] = useState<readonly ArchivedSessionItem[]>([]);
  const [undoToast, setUndoToast] = useState<{ machineId: string; paneId: string; label: string } | null>(null);
  const undoTimerRef = useRef(0);
  const [selection, setSelection] = useState<NewSessionSelection>({
    machineId: "local",
    workspaceId: "",
    cwd: "",
    worktreeBranch: "",
    agentKind: "codex",
    model: "",
    effort: "",
    speed: "",
    permission: "on_request",
  });

  const paneCacheRef = useRef(new Map<string, PaneCacheEntry>());
  const commandsCacheRef = useRef(new Map<string, readonly CommandItem[]>());
  const cursorRef = useRef("");
  const startOffsetRef = useRef(0);
  const transcriptGeneration = useRef(0);
  const endOffsetRef = useRef(0);
  const transcriptPathRef = useRef<string | null>(null);
  const activeKeyRef = useRef("");
  const activeRef = useRef<ActivePaneRef | null>(null);
  activeRef.current = active;
  const pollGenRef = useRef(0);
  const pollInFlightRef = useRef(false);
  const paneClosedRef = useRef(false);
  const wsConnectedRef = useRef(false);
  const fleetSigRef = useRef("");

  const subscribeSpaces = useCallback(
    (cb: () => void) => (spaces ? spaces.subscribe(cb) : () => {}),
    [spaces],
  );
  const getIsSpaceActive = useCallback(
    () => (!spaces ? true : spaces.snapshot().activeId === "herdr"),
    [spaces],
  );
  const isSpaceActive = useSyncExternalStore(subscribeSpaces, getIsSpaceActive, () => true);

  const activeMeta = useMemo(() => {
    if (!active || !fleet) return null;
    const m = fleet.machines.find((x) => x.id === active.machineId);
    if (!m) return null;
    for (const p of m.projects) {
      const s = p.sessions.find((x) => x.pane_id === active.paneId);
      if (s) return { machine: m, project: p, session: s };
    }
    return null;
  }, [active, fleet]);

  const modelMachine = active?.machineId ?? selection.machineId;
  const modelRunner = active ? activeMeta?.session.agent || "" : selection.agentKind;
  const activeCwd = active ? activeMeta?.project.cwd || "" : selection.cwd;
  const cacheSlot = `${modelMachine}/${modelRunner}`;
  const catalog = modelRunner ? catalogMap[cacheSlot] ?? null : null;
  const hasFleet = Boolean(fleet);

  const triggerCatalogRefresh = useCallback(() => {
    forceCatalogRefreshRef.current = true;
    setCatalogGeneration((n) => n + 1);
  }, []);

  useEffect(() => {
    if (!hasFleet || !modelRunner) return;
    let cancelled = false;
    const doRefresh = forceCatalogRefreshRef.current;
    forceCatalogRefreshRef.current = false;
    void api
      .models(modelMachine, modelRunner, doRefresh)
      .then((result) => {
        if (!cancelled) {
          setCatalogMap((prev) => ({ ...prev, [cacheSlot]: result }));
        }
      })
      .catch(() => {
        if (!cancelled) {
          setCatalogMap((prev) =>
            prev[cacheSlot] ? prev : { ...prev, [cacheSlot]: { state: "unavailable", models: [] } },
          );
        }
      });
    return () => {
      cancelled = true;
    };
  }, [api, cacheSlot, catalogGeneration, modelMachine, modelRunner, hasFleet]);

  // ⌘F / Ctrl+F 打开对话内查找栏。
  useEffect(() => {
    const onKey = (ev: KeyboardEvent) => {
      if ((ev.metaKey || ev.ctrlKey) && ev.key.toLowerCase() === "f" && activeRef.current) {
        ev.preventDefault();
        setFindOpen(true);
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);

  const loadFleet = statusBus.refresh;
  useEffect(() => {
    if (!isSpaceActive) return;
    statusBus.onFleet = (snap) => {
      const sig = fleetSignature(snap);
      if (sig !== fleetSigRef.current) {
        fleetSigRef.current = sig;
        setFleet(snap);
      }
      setSelection((prev) => {
        const m = snap.machines.find((x) => x.id === prev.machineId) ?? snap.machines[0];
        if (!m) return prev;
        const p = m.projects.find((x) => x.workspace_id === prev.workspaceId) ?? m.projects[0];
        const nextWorkspaceId = p?.workspace_id ?? "";
        const nextCwd = p?.cwd ?? prev.cwd;
        if (prev.machineId === m.id && prev.workspaceId === nextWorkspaceId && prev.cwd === nextCwd) {
          return prev;
        }
        return {
          ...selectMachine(prev, m.id),
          workspaceId: nextWorkspaceId,
          cwd: nextCwd,
        };
      });
    };
    if (!document.hidden) void loadFleet(!fleetSigRef.current);
    return () => { statusBus.onFleet = undefined; };
  }, [isSpaceActive, loadFleet, statusBus]);

  // 为在线机器上的 Git 项目静默探测 PR / CI 状态徽标（后端 60s 缓存）。
  useEffect(() => {
    if (!fleet) return;
    let alive = true;
    for (const m of fleet.machines) {
      if (!m.online) continue;
      for (const p of m.projects) {
        if (!p.branch || !p.cwd) continue;
        const key = `${m.id}:${p.cwd}`;
        if (prMap[key] !== undefined) continue;
        void api
          .prs(m.id, p.cwd)
          .then((res) => {
            if (alive) setPrMap((prev) => ({ ...prev, [key]: res.prs }));
          })
          .catch(() => {
            if (alive) setPrMap((prev) => ({ ...prev, [key]: [] }));
          });
      }
    }
    return () => {
      alive = false;
    };
  }, [api, fleet]);

  const applyChatDelta = useCallback(
    (key: string, res: {
      cursor?: string;
      items?: readonly ChatItem[];
      offset?: number;
      start_offset?: number;
      end_offset?: number;
      has_older?: boolean;
      transcript_path?: string | null;
      status?: string;
      approval?: BlockedApproval | null;
      settings?: SessionSettings;
      pending_model?: PendingModelSwitch | null;
      pending_permission?: string | null;
      reset?: boolean;
    }, mode: "tail" | "since" | "older") => {
      const pathSwitched = Boolean(
        res.transcript_path && transcriptPathRef.current && res.transcript_path !== transcriptPathRef.current,
      );
      if (mode === "older" && (pathSwitched || res.end_offset !== startOffsetRef.current)) throw new Error("历史游标已失效");
      if (mode === "since" && !res.reset && res.start_offset !== undefined && res.start_offset !== endOffsetRef.current) return;
      if (mode !== "older") cursorRef.current = res.cursor ?? "";
      if (res.transcript_path || res.reset) transcriptPathRef.current = res.transcript_path ?? null;
      const nextEnd = res.end_offset ?? res.offset ?? endOffsetRef.current;
      const nextStart = res.start_offset ?? startOffsetRef.current;

      if (mode === "tail" || res.reset || pathSwitched) {
        transcriptGeneration.current++;
        startOffsetRef.current = res.start_offset ?? 0;
        endOffsetRef.current = nextEnd;
        setHasOlder(Boolean(res.has_older));
      } else if (mode === "older") {
        startOffsetRef.current = nextStart;
        setHasOlder(Boolean(res.has_older));
      } else {
        endOffsetRef.current = Math.max(endOffsetRef.current, nextEnd);
      }

      // An all-filtered window must not keep the shared intersection
      // observer draining gigabytes of history without user interaction.
      const page = res.items ?? [];
      const incoming: readonly ChatItem[] = res.has_older && page.every((item) => item.kind === "notice" && !item.steps)
        ? [{ id: "history:" + nextStart, kind: "notice", text: "继续加载更早的消息", history_gap: true }, ...page]
        : page;
      const shouldReplace = mode === "tail" || Boolean(res.reset) || pathSwitched;
      const previous = paneCacheRef.current.get(key);
      const next = shouldReplace ? mergeChatItems([], incoming)
        : mergeChatItems(previous?.items ?? [], incoming, mode === "older");
      const state = mode === "older" ? {} : res;
      paneCacheRef.current.delete(key);
      paneCacheRef.current.set(key, {
        cursor: cursorRef.current,
        items: next,
        startOffset: startOffsetRef.current,
        endOffset: endOffsetRef.current,
        hasOlder: mode === "since" && !shouldReplace ? previous?.hasOlder ?? false : Boolean(res.has_older),
        transcriptPath: transcriptPathRef.current,
        status: state.status ?? previous?.status ?? "idle",
        approval: state.approval !== undefined ? state.approval : previous?.approval ?? null,
        settings: state.settings ?? previous?.settings,
        pendingModel: state.pending_model !== undefined ? state.pending_model : previous?.pendingModel,
        pendingPermission: state.pending_permission !== undefined ? state.pending_permission : previous?.pendingPermission,
      });
      if (paneCacheRef.current.size > 12) paneCacheRef.current.delete(paneCacheRef.current.keys().next().value!);
      if (next !== previous?.items) setTranscript({ key, items: next });
      if (mode === "older") return;
      if (res.status !== undefined) {
        setPaneStatus((prev) => (prev === res.status ? prev : res.status!));
        if (res.status !== "working") setStopping(false);
      }
      if (res.approval !== undefined) {
        setApproval((prev) => {
          const prevFp = prev?.fingerprint ?? "";
          const nextFp = res.approval?.fingerprint ?? "";
          if (prev === res.approval || (prev && res.approval && prevFp === nextFp && prev.question === res.approval.question)) {
            return prev;
          }
          return res.approval ?? null;
        });
      }
      if (res.pending_model !== undefined) {
        setPendingModel((prev) => {
          if (
            prev === res.pending_model ||
            (prev && res.pending_model && prev.model === res.pending_model.model && prev.effort === res.pending_model.effort)
          ) {
            return prev;
          }
          return res.pending_model ?? null;
        });
      }
      if (res.pending_permission !== undefined) {
        setPendingPermission((prev) => (prev === res.pending_permission ? prev : res.pending_permission ?? null));
      }
      if (res.settings && Object.keys(res.settings).length > 0) {
        setPaneSettings((prev) => {
          const cur = prev[key];
          const incomingSettings = res.settings!;
          if (
            cur &&
            Object.entries(incomingSettings).every(([k, v]) => (cur as Record<string, unknown>)[k] === v)
          ) {
            return prev;
          }
          return { ...prev, [key]: { ...cur, ...incomingSettings } };
        });
      }
      setReadState("ready");
    },
    [],
  );

  const pollChat = useCallback(
    async (target: ActivePaneRef, reset = false) => {
      const key = `${target.machineId}/${target.paneId}`;
      if (!reset && (pollInFlightRef.current || paneClosedRef.current)) return;
      const gen = reset ? ++pollGenRef.current : pollGenRef.current;
      pollInFlightRef.current = true;
      const cached = reset ? paneCacheRef.current.get(key) : undefined;

      if (reset) {
        paneClosedRef.current = false;
        setLoadingOlder(false);
        cursorRef.current = cached?.cursor ?? "";
        setActionErr("");
        setStopping(false);
        if (cached && cached.items.length > 0) {
          // 命中内存缓存：0ms 立即展示，不清空列表，后台静默 since 补齐！
          startOffsetRef.current = cached.startOffset;
          endOffsetRef.current = cached.endOffset;
          transcriptPathRef.current = cached.transcriptPath;
          setTranscript({ key, items: cached.items });
          setHasOlder(cached.hasOlder);
          setPaneStatus(cached.status);
          setApproval(cached.approval);
          setPendingModel(cached.pendingModel ?? null);
          setPendingPermission(cached.pendingPermission ?? null);
          setReadState("ready");
        } else {
          startOffsetRef.current = 0;
          endOffsetRef.current = 0;
          transcriptPathRef.current = null;
          setTranscript(null);
          setHasOlder(false);
          setApproval(null);
          setPendingModel(null);
          setPendingPermission(null);
          setReadState("loading");
          setPaneStatus("idle");
        }
      }

      try {
        const useTail = !paneCacheRef.current.has(key) || (reset && !cached?.items.length);
        const res = useTail
          ? await api.chatTail(target.machineId, target.paneId, 60)
          : await api.chat(target.machineId, target.paneId, endOffsetRef.current, cursorRef.current);
        if (activeKeyRef.current !== key || pollGenRef.current !== gen) return;

        const pathSwitched =
          Boolean(res.transcript_path) &&
          transcriptPathRef.current !== null &&
          res.transcript_path !== transcriptPathRef.current;
        if (pathSwitched) {
          transcriptPathRef.current = res.transcript_path;
          const fresh = await api.chatTail(target.machineId, target.paneId, 60);
          if (activeKeyRef.current !== key || pollGenRef.current !== gen) return;
          applyChatDelta(key, fresh, "tail");
          return;
        }
        applyChatDelta(key, res, useTail ? "tail" : "since");
      } catch (err) {
        if (activeKeyRef.current !== key || pollGenRef.current !== gen) return;
        if (!cached) setReadState("unavailable");
        const status = (err as { status?: number })?.status;
        if (status === 413) {
          paneClosedRef.current = true;
          setActionErr("单条会话记录超过 16 MiB，请在终端查看。");
        }
        if (status === 404) {
          paneClosedRef.current = true;
          setApproval(null);
          setActionErr("该窗格已关闭，已停止同步。");
        }
      } finally {
        if (pollGenRef.current === gen) {
          pollInFlightRef.current = false;
        }
      }
    },
    [api, applyChatDelta],
  );

  const handleLoadOlder = useCallback(async (request?: HistoryRequest) => {
    const target = activeRef.current;
    if (!target || loadingOlder || !hasOlder || startOffsetRef.current <= 0) return;
    const key = `${target.machineId}/${target.paneId}`;
    const gen = pollGenRef.current;
    const before = startOffsetRef.current;
    const transcript = transcriptGeneration.current;
    setLoadingOlder(true);
    try {
      const res = await api.chatOlder(target.machineId, target.paneId, before, endOffsetRef.current, cursorRef.current, undefined, request?.signal);
      await request?.waitForCommit();
      if (request?.signal.aborted || activeKeyRef.current !== key || gen !== pollGenRef.current
        || transcript !== transcriptGeneration.current || before !== startOffsetRef.current) return;
      if (res.start_offset === undefined || res.start_offset >= before) throw new Error("历史游标没有前进");
      applyChatDelta(key, res, "older");
    } finally {
      if (gen === pollGenRef.current) setLoadingOlder(false);
    }
  }, [api, applyChatDelta, hasOlder, loadingOlder]);

  // 全局 Fleet 事件 WebSocket（180ms 合并防抖，切离空间时关闭）。
  useEffect(() => {
    if (!isSpaceActive) return;
    let closed = false;
    let ws: WebSocket | null = null;
    let timer = 0;
    let fleetDebounce = 0;
    const scheduleFleet = () => {
      if (fleetDebounce) return;
      fleetDebounce = window.setTimeout(() => {
        fleetDebounce = 0;
        if (closed || document.hidden) return;
        void loadFleet(false);
      }, 180);
    };
    const connect = (reconnecting = false) => {
      if (closed) return;
      try {
        ws = new WebSocket(api.eventsUrl());
        // 首次进入空间已有首读，重连时补齐断线期间错过的变更。
        ws.onopen = () => {
          if (reconnecting && !closed && !document.hidden) void loadFleet(false);
        };
        ws.onmessage = (ev) => {
          try {
            const msg = JSON.parse(String(ev.data)) as { type?: string };
            if (msg.type === "ping") return;
          } catch {
            return;
          }
          if (closed || document.hidden) return;
          scheduleFleet();
          if (activeRef.current && !paneClosedRef.current && !wsConnectedRef.current) {
            void pollChat(activeRef.current, false);
          }
        };
        ws.onclose = () => {
          if (!closed) timer = window.setTimeout(() => connect(true), 2500);
        };
      } catch {
        if (!closed) timer = window.setTimeout(() => connect(true), 3000);
      }
    };
    connect();
    return () => {
      closed = true;
      window.clearTimeout(timer);
      window.clearTimeout(fleetDebounce);
      ws?.close();
    };
  }, [api, isSpaceActive, loadFleet, pollChat]);

  const activeSessionKey = active ? `${active.machineId}/${active.paneId}` : "";
  const workbenchLayout = useMemo<WorkbenchLayout>(() => {
    if (!activeSessionKey) return defaultWorkbenchLayout();
    return workbenchLayoutsByKey[activeSessionKey] ?? readWorkbenchLayout(activeSessionKey);
  }, [activeSessionKey, workbenchLayoutsByKey]);

  // 逐窗格专属增量 WebSocket（替代 1.5s 全量轮询；断线时自动回退温和兜底；离开空间时自动休眠）。
  useEffect(() => {
    if (!active) {
      activeKeyRef.current = "";
      wsConnectedRef.current = false;
      setFindOpen(false);
      return;
    }
    if (!isSpaceActive) {
      wsConnectedRef.current = false;
      return;
    }
    const key = `${active.machineId}/${active.paneId}`;
    activeKeyRef.current = key;
    let disposed = false;
    let chatWs: WebSocket | null = null;
    let reconnectTimer = 0;

    const connectChatWs = () => {
      if (disposed || paneClosedRef.current) return;
      // An initial HTTP failure has no high-water mark. Retry the aligned tail
      // before subscribing, otherwise offset zero replays the entire file.
      if (!paneCacheRef.current.has(key)) {
        reconnectTimer = window.setTimeout(() => {
          if (document.hidden) connectChatWs();
          else void pollChat(active).then(connectChatWs);
        }, 2000);
        return;
      }
      try {
        const url = api.chatWsUrl(active.machineId, active.paneId, endOffsetRef.current, cursorRef.current);
        chatWs = new WebSocket(url);
        chatWs.onopen = () => {
          if (disposed) return;
          wsConnectedRef.current = true;
        };
        chatWs.onmessage = (ev) => {
          if (disposed || activeKeyRef.current !== key) return;
          try {
            const msg = JSON.parse(String(ev.data)) as {
              type?: string;
              message?: string;
              items?: readonly ChatItem[];
              offset?: number;
              end_offset?: number;
              status?: string;
              approval?: BlockedApproval | null;
              settings?: SessionSettings;
              pending_model?: PendingModelSwitch | null;
              pending_permission?: string | null;
              transcript_path?: string | null;
              reset?: boolean;
            };
            if (msg.type === "ping") return;
            if (msg.type === "closed") {
              paneClosedRef.current = true;
              setActionErr(msg.message || "该窗格已关闭，已停止同步。");
              setApproval(null);
              return;
            }
            if (msg.type === "delta" || msg.type === "state") {
              applyChatDelta(key, msg, msg.reset ? "tail" : "since");
            }
          } catch {
            // 忽略畸形帧
          }
        };
        chatWs.onclose = () => {
          if (disposed) return;
          wsConnectedRef.current = false;
          if (!disposed && !paneClosedRef.current) {
            reconnectTimer = window.setTimeout(connectChatWs, 2000);
          }
        };
      } catch {
        wsConnectedRef.current = false;
      }
    };

    void pollChat(active, true).then(() => {
      if (!disposed && activeKeyRef.current === key) connectChatWs();
    });

    const fallbackInterval = window.setInterval(() => {
      if (!document.hidden && !wsConnectedRef.current && !paneClosedRef.current && paneCacheRef.current.has(key)) {
        void pollChat(active, false);
      }
    }, 3500);

    return () => {
      disposed = true;
      ++pollGenRef.current;
      wsConnectedRef.current = false;
      window.clearTimeout(reconnectTimer);
      window.clearInterval(fallbackInterval);
      chatWs?.close();
    };
  }, [active, api, applyChatDelta, isSpaceActive, pollChat]);

  const updateWorkbenchLayout = useCallback((next: WorkbenchLayout) => {
    const key = activeKeyRef.current;
    if (!key) return;
    saveWorkbenchLayout(key, next);
    setWorkbenchLayoutsByKey((prev) => ({ ...prev, [key]: next }));
    if (isWorkbenchToolVisible(next, "design")) setDesignAttention(false);
  }, []);

  const openWorkbenchTab = useCallback(
    (tab: CoreWorkbenchTabId, opts?: { toggle?: boolean; diffFile?: string; file?: string; newInstance?: boolean }) => {
      const key = activeKeyRef.current;
      if (!key) return;
      setWorkbenchLayoutsByKey((prevMap) => {
        const prev = prevMap[key] ?? readWorkbenchLayout(key);
        const shouldClose = Boolean(opts?.toggle && isWorkbenchToolVisible(prev, tab));
        const next: WorkbenchLayout = shouldClose
          ? { ...prev, open: false, maximized: false }
          : openWorkbenchTool(prev, tab, { newInstance: opts?.newInstance ?? false });
        saveWorkbenchLayout(key, next);
        return { ...prevMap, [key]: next };
      });
      if (tab === "design") setDesignAttention(false);
      if (opts?.diffFile) setFocusDiffFile(opts.diffFile);
      if (opts?.file) setFocusFile(opts.file);
    },
    [],
  );

  // 将工作台文件/行号引用直接追加到当前对话输入框（遵循 design.md 3.6 原生撤销栈约定）
  const handleInsertRefToComposer = useCallback((snippet: string) => {
    const stage = workspaceRef.current?.querySelector(".herdr-stage");
    const textarea = stage?.querySelector("textarea") as HTMLTextAreaElement | null;
    if (!textarea) {
      void navigator.clipboard?.writeText?.(snippet).catch(() => {});
      return;
    }
    textarea.focus();
    const prefix = textarea.value && !textarea.value.endsWith("\n") ? "\n\n" : "";
    textarea.setSelectionRange(textarea.value.length, textarea.value.length);
    const ok = document.execCommand?.("insertText", false, `${prefix}${snippet}\n`);
    if (!ok) {
      const nextVal = `${textarea.value}${prefix}${snippet}\n`;
      const setter = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")?.set;
      setter?.call(textarea, nextVal);
      textarea.dispatchEvent(new Event("input", { bubbles: true }));
    }
  }, []);

  // 预热当前运行器的 $/\/ 补全命令目录（含 Codex $skills 与 Agy /workflows + $skills）。
  useEffect(() => {
    if (!hasFleet || !modelRunner) return;
    const key = `${modelMachine}|${modelRunner}|${activeCwd}`;
    if (commandsCacheRef.current.has(key)) return;
    void api
      .commands(modelMachine, modelRunner, activeCwd, "all")
      .then((res) => {
        commandsCacheRef.current.set(key, res.commands);
      })
      .catch(() => {});
  }, [api, hasFleet, modelMachine, modelRunner, activeCwd]);

  // 构造接入 Akashic 原生 `.composer-suggest` 浮层的 $/\/@ 补全提供者。
  const suggestProviders = useMemo<readonly SurfaceSuggestProvider[]>(() => {
    const cmdKey = `${modelMachine}|${modelRunner}|${activeCwd}`;
    const loadCommands = async (sigil: "$" | "/"): Promise<readonly CommandItem[]> => {
      let cached = commandsCacheRef.current.get(cmdKey);
      if (!cached) {
        try {
          const res = await api.commands(modelMachine, modelRunner, activeCwd, "all");
          cached = res.commands;
          commandsCacheRef.current.set(cmdKey, cached);
        } catch {
          cached = [];
        }
      }
      return cached.filter((c) => c.sigil === sigil);
    };

    const skillsProvider: SurfaceSuggestProvider = {
      id: "herdr.skills",
      label: modelRunner === "agy" ? "Antigravity 技能" : "技能 ($skill)",
      sigils: ["$"],
      prefix: "$",
      empty: "当前工作区未发现技能",
      load: async (q: string) => {
        const list = await loadCommands("$");
        const needle = q.trim().toLowerCase();
        return list
          .filter((c) => !needle || c.name.toLowerCase().includes(needle) || c.description.toLowerCase().includes(needle))
          .slice(0, 20)
          .map((c) => ({
            token: c.name,
            label: c.name,
            description: c.description || "",
            badge: c.source || undefined,
          }));
      },
    };

    const slashProvider: SurfaceSuggestProvider = {
      id: "herdr.slash",
      label: modelRunner === "agy" ? "Workflow 与斜杠命令" : "斜杠命令",
      sigils: ["/"],
      prefix: "/",
      empty: "没有匹配的斜杠命令",
      load: async (q: string) => {
        const list = await loadCommands("/");
        const needle = q.trim().toLowerCase();
        return list
          .filter((c) => !needle || c.name.toLowerCase().includes(needle) || c.description.toLowerCase().includes(needle))
          .slice(0, 20)
          .map((c) => ({
            token: c.name,
            label: c.name,
            description: c.description || "",
            badge: c.source || undefined,
          }));
      },
    };

    const filesProvider: SurfaceSuggestProvider = {
      id: "herdr.files",
      label: "工作区文件",
      sigils: ["@"],
      prefix: "@",
      empty: activeCwd ? "没有匹配的工作区文件" : "请先选择项目目录",
      load: async (q: string) => {
        if (!activeCwd) return [];
        try {
          const res = await api.files(modelMachine, activeCwd, q, 24);
          return res.files.map((f) => ({
            token: f.path,
            label: f.name,
            description: f.path,
            badge: f.is_dir ? "目录" : "文件",
          }));
        } catch {
          return [];
        }
      },
    };

    return [skillsProvider, slashProvider, filesProvider];
  }, [api, modelMachine, modelRunner, activeCwd]);

  const handleStartNew = useCallback((machineId?: string, project?: HerdrProjectMeta) => {
    setActive(null);
    setTranscript(null);
    setHasOlder(false);
    setApproval(null);
    setPendingModel(null);
    setPendingPermission(null);
    setOptimistic(null);
    setActionErr("");
    setPaneStatus("idle");
    setStopping(false);
    setReadState("ready");
    setFindOpen(false);
    if (machineId) {
      setSelection((prev) => ({
        ...selectMachine(prev, machineId),
        workspaceId: project?.workspace_id ?? (prev.machineId === machineId ? prev.workspaceId : ""),
        cwd: project?.cwd ?? (prev.machineId === machineId ? prev.cwd : ""),
      }));
    }
  }, []);

  const handleSelectSession = useCallback(
    (machine: HerdrMachineMeta, project: HerdrProjectMeta, session: HerdrSessionMeta) => {
      setOptimistic(null);
      setFindOpen(false);
      setActive((prev) =>
        prev &&
        prev.machineId === machine.id &&
        prev.workspaceId === project.workspace_id &&
        prev.paneId === session.pane_id
          ? prev
          : { machineId: machine.id, workspaceId: project.workspace_id, paneId: session.pane_id },
      );
    },
    [],
  );

  const handlePeekScreen = useCallback(
    (machine: HerdrMachineMeta, project: HerdrProjectMeta, session: HerdrSessionMeta) => {
      const key = `${machine.id}/${session.pane_id}`;
      const prev = readWorkbenchLayout(key);
      const next: WorkbenchLayout = { ...openWorkbenchTool(prev, "terminal", { newInstance: false }), maximized: false };
      saveWorkbenchLayout(key, next);
      setWorkbenchLayoutsByKey((prevMap) => ({ ...prevMap, [key]: next }));
      setActive((cur) =>
        cur &&
        cur.machineId === machine.id &&
        cur.workspaceId === project.workspace_id &&
        cur.paneId === session.pane_id
          ? cur
          : { machineId: machine.id, workspaceId: project.workspace_id, paneId: session.pane_id },
      );
    },
    [],
  );

  const handleCloseSession = useCallback(
    async (machineId: string, paneId: string) => {
      try {
        await api.closeSession(machineId, paneId);
        paneCacheRef.current.delete(`${machineId}/${paneId}`);
        if (activeRef.current?.machineId === machineId && activeRef.current?.paneId === paneId) {
          handleStartNew(machineId);
        }
        await loadFleet(true);
      } catch (e) {
        setActionErr(e instanceof Error ? e.message : String(e));
      }
    },
    [api, handleStartNew, loadFleet],
  );

  const handleArchiveSession = useCallback(
    async (machineId: string, paneId: string, archived: boolean) => {
      try {
        await api.archiveSession(machineId, paneId, archived);
        if (archived) {
          if (activeRef.current?.machineId === machineId && activeRef.current?.paneId === paneId) {
            handleStartNew(machineId);
          }
          window.clearTimeout(undoTimerRef.current);
          setUndoToast({ machineId, paneId, label: "已归档会话" });
          undoTimerRef.current = window.setTimeout(() => setUndoToast(null), 3500);
        } else {
          setUndoToast(null);
        }
        await loadFleet(true);
        void api.listArchived().then((r) => setArchivedItems(r.items)).catch(() => {});
      } catch (e) {
        setActionErr(e instanceof Error ? e.message : String(e));
      }
    },
    [api, handleStartNew, loadFleet],
  );

  const handleLoadArchived = useCallback(() => {
    void api
      .listArchived()
      .then((r) => setArchivedItems(r.items))
      .catch(() => {});
  }, [api]);

  const handleSearchRemote = useCallback(async (q: string) => (await api.search(q)).hits, [api]);
  const handleCloseSessionProp = useCallback((m: string, p: string) => void handleCloseSession(m, p), [handleCloseSession]);
  const handlePinSession = useCallback(
    (m: string, p: string, pinned: boolean) => {
      void api.setPin(m, p, pinned).then(() => loadFleet(false));
    },
    [api, loadFleet],
  );
  const handleMuteSession = useCallback(
    (m: string, p: string, muted: boolean) => {
      void api.setMute(m, p, muted).then(() => loadFleet(false));
    },
    [api, loadFleet],
  );
  const handleRenameSession = useCallback(
    (m: string, p: string, title: string) => {
      void api.renameSession(m, p, title).then(() => loadFleet(false));
    },
    [api, loadFleet],
  );
  const handleArchiveSessionProp = useCallback(
    (m: string, p: string, archived: boolean) => void handleArchiveSession(m, p, archived),
    [handleArchiveSession],
  );
  const handleRestartSession = useCallback(
    (m: string, p: string) => {
      void api
        .restartSession(m, p)
        .then(() => loadFleet(true))
        .catch((e) => setActionErr(e instanceof Error ? e.message : String(e)));
    },
    [api, loadFleet],
  );
  const handleOpenNewProject = useCallback((m: HerdrMachineMeta) => setNewProjectMachine(m), []);
  const handleOpenMachines = useCallback(() => setMachinesModalOpen(true), []);
  const handleRefreshFleet = useCallback(() => void loadFleet(true), [loadFleet]);
  const handleCloseFind = useCallback(() => setFindOpen(false), []);

  const selectedKey = active ? `${active.machineId}/${active.paneId}` : null;
  // 切窗格后，旧消息不能借新机器的权限取图。等该窗格的缓存或响应就绪再展示。
  const items = transcript?.key === selectedKey ? transcript.items : EMPTY_ITEMS;
  const surfaceId = selectedKey ? `herdr:${selectedKey}` : `new:herdr:${selection.machineId}/${selection.workspaceId}`;
  const chosenModel =
    selection.model && (!catalog || catalog.state !== "ready" || catalog.models.some(({ id }) => id === selection.model))
      ? selection.model
      : "";

  const handleSend: ConversationSurfaceState["send"] = async (text, files) => {
    setBusySend(true);
    setActionErr("");
    setOptimistic({
      target: surfaceId,
      knownIds: new Set(items.map(({ id }) => id)),
      item: { id: createLocalId(), kind: "user", text, time: new Date().toISOString() },
    });
    try {
      const machineId = active?.machineId ?? selection.machineId;
      if (!active && selection.model && !chosenModel) {
        throw new Error("目标机器的可用模型已变化，请重新选择模型。");
      }
      const imagePaths: string[] = [];
      for (const file of files) {
        if (!file.mediaType?.startsWith("image/") || !file.url) throw new Error("Herdr 仅支持图片附件。");
        const blob = await (await fetch(file.url)).blob();
        imagePaths.push(
          (await api.uploadImage(machineId, new File([blob], file.filename ?? "image.png", { type: file.mediaType }))).path,
        );
      }
      if (!active) {
        const effectiveEffort = chosenModel ? selection.effort : "";
        const res = await api.createSession({
          machine_id: selection.machineId,
          workspace_id: selection.workspaceId,
          cwd: selection.cwd,
          worktree_branch: selection.worktreeBranch,
          agent_kind: selection.agentKind,
          model: chosenModel,
          effort: effectiveEffort,
          speed: selection.agentKind === "codex" && selection.speed ? selection.speed : undefined,
          permission: resolvePermissionForRunner(selection.agentKind, selection.permission, activeHarness),
          prompt: text,
          image_paths: imagePaths,
        });
        const key = `${res.machine_id}/${res.pane_id}`;
        const id = `herdr:${key}`;
        if (chosenModel) {
          setPaneSettings((previous) => ({ ...previous, [key]: { model: chosenModel, effort: effectiveEffort } }));
        }
        if (!activeRef.current) {
          setOptimistic((prev) => (prev?.target === surfaceId ? { ...prev, target: id } : prev));
          setActive({ machineId: res.machine_id, workspaceId: res.workspace_id, paneId: res.pane_id });
        }
        void loadFleet(true);
        return id;
      }
      await api.sendPrompt(active.machineId, active.paneId, text, imagePaths);
      void pollChat(active, false);
      return undefined;
    } catch (issue) {
      setOptimistic((prev) => (prev?.target === surfaceId ? null : prev));
      throw issue;
    } finally {
      setBusySend(false);
    }
  };

  const handleSteer = useCallback(
    async (text: string): Promise<boolean> => {
      if (!active || !text.trim()) return false;
      try {
        await api.sendPrompt(active.machineId, active.paneId, text.trim(), []);
        void pollChat(active, false);
        return true;
      } catch (e) {
        setActionErr(e instanceof Error ? e.message : String(e));
        return false;
      }
    },
    [active, api, pollChat],
  );

  const handleAnswer = async (body: {
    option?: number;
    options?: number[];
    text?: string;
    cancel?: boolean;
    expected_fingerprint?: string;
  }) => {
    if (!active) return;
    setBusyAnswer(true);
    setActionErr("");
    try {
      await api.answer(active.machineId, active.paneId, body);
      await loadFleet(false);
      await pollChat(active, false);
    } catch (e) {
      setActionErr(e instanceof Error ? e.message : String(e));
      await pollChat(active, false);
    } finally {
      setBusyAnswer(false);
    }
  };

  const pendingVisible =
    optimistic &&
    optimistic.target === surfaceId &&
    !items.some((item) => item.kind === "user" && !optimistic.knownIds.has(item.id));
  const isRunning = busySend || paneStatus === "working";
  const displayedItems = useMemo(
    () => (pendingVisible && optimistic ? [...items, optimistic.item] : items),
    [items, optimistic, pendingVisible],
  );
  const timeline = useMemo(
    () => toTimeline(displayedItems, surfaceId, isRunning),
    [displayedItems, surfaceId, isRunning],
  );
  const turnAnchors = useMemo(() => extractTurnAnchors(timeline), [timeline]);
  const changedFiles = useMemo(() => extractChangedFiles(displayedItems), [displayedItems]);

  const machine = fleet?.machines.find(({ id }) => id === (active?.machineId ?? selection.machineId));
  const activeHarness = fleet?.harnesses.find((h) => h.id === modelRunner);
  // 切换运行器或首次拉取目录时保持可发送态，避免输入框 placeholder 在"说说想做什么..."与"先写下想说的话..."之间跳变。
  const canStart = !fleet
    ? true
    : Boolean(machine?.online) && (!catalog || catalog.state === "ready" || catalog.state === "unsupported");

  const currentSettings = selectedKey ? paneSettings[selectedKey] : undefined;
  const changing = selectedKey ? changes[selectedKey] : undefined;
  const sessionTitle = activeMeta
    ? (() => {
        const raw = (activeMeta.session.title || "").trim();
        const isNumericPlaceholder = /^\d+$/.test(raw);
        if (raw && raw !== activeMeta.session.agent && !(isNumericPlaceholder && activeMeta.session.agent)) {
          return raw;
        }
        return activeMeta.session.agent ? `${runnerDisplayName(activeMeta.session.agent)} · 新会话` : "终端窗格";
      })()
    : "";

  const handleStop = useCallback(() => {
    const cur = activeRef.current;
    if (!cur) return;
    setStopping(true);
    void api.sendKeys(cur.machineId, cur.paneId, ["ctrl+c"]).catch((e) => {
      setStopping(false);
      setActionErr(String(e));
    });
  }, [api]);

  useEffect(() => {
    let alive = true;
    void api
      .capabilities()
      .then((res) => {
        if (alive) setCaps(res);
      })
      .catch(() => {
        // 保持默认能力探测回退
      });
    return () => {
      alive = false;
    };
  }, [api]);

  // P0 安全边界：交互图调用 window.sendPrompt 时只填充绑定原窗格的输入框草稿，由用户审阅后确认发送，不自动代发。
  const handleVisualPrompt = useCallback(
    (expectedPaneKey: string, promptText: string) => {
      const trimmed = promptText.trim().slice(0, 4000);
      if (!trimmed) return;
      const cur = activeRef.current;
      const curKey = cur ? `${cur.machineId}/${cur.paneId}` : "";
      if (!expectedPaneKey || curKey !== expectedPaneKey) return;
      handleInsertRefToComposer(trimmed);
    },
    [handleInsertRefToComposer],
  );

  // 遵循 ADR 0132：Agent 调 design_* 时，桌面端若收起则自动展开一次并聚焦「设计」标签，窄屏只亮提醒点不强行拽走用户。
  const handleRevealDesign = useCallback(
    (turnKey: string) => {
      if (turnKey && revealedDesignTurnsRef.current.has(turnKey)) return;
      if (turnKey) revealedDesignTurnsRef.current.add(turnKey);
      if (workbenchNarrow || (workbenchLayout.open && !isWorkbenchToolVisible(workbenchLayout, "design"))) {
        setDesignAttention(true);
        return;
      }
      openWorkbenchTab("design", { toggle: false });
    },
    [openWorkbenchTab, workbenchLayout, workbenchNarrow],
  );

  const machineIdForAttachment = machine?.id ?? "";
  const activePaneKeyForAttachment = active ? `${active.machineId}/${active.paneId}` : "";
  const imageMachine = active?.machineId;
  const markdownImages = useMemo<ConversationSurfaceState["markdownImages"]>(() => imageMachine ? {
    resolve: machineImagePath,
    load: (path) => api.loadImageUrl(imageMachine, path),
    open: openLightbox,
  } : undefined, [api, imageMachine, openLightbox]);
  const loadDetail = useCallback(async (id: string) => {
    const target = activeRef.current;
    const key = activeKeyRef.current;
    const gen = pollGenRef.current;
    const row = paneCacheRef.current.get(key)?.items.find((item) => item.id === id);
    if (!target || !row || (!row.detail && !row.steps)) return;
    const incoming = await api.chatDetail(target.machineId, target.paneId, row, endOffsetRef.current, cursorRef.current);
    const entry = paneCacheRef.current.get(key);
    if (!entry || key !== activeKeyRef.current || gen !== pollGenRef.current) return;
    const index = entry.items.indexOf(row);
    if (index < 0) return;
    const next = [...entry.items];
    next.splice(index, 1, ...incoming);
    entry.items = next;
    setTranscript({ key, items: next });
  }, [api]);
  const loadToolResult = useCallback<NonNullable<ConversationSurfaceState["loadToolResult"]>>(
    (row) => loadDetail(row.id.slice(surfaceId.length + 1, -":result".length)), [loadDetail, surfaceId],
  );
  const renderAttachment = useCallback<NonNullable<ConversationSurfaceState["renderAttachment"]>>(
    ({ artifact_id, filename }) => {
      if (artifact_id === "herdr-history") {
        return <button type="button" className="herdr-steps" disabled={loadingOlder} onClick={() => {
          void handleLoadOlder().catch(() => setActionErr("历史读取失败，请重试。"));
        }}>{filename}</button>;
      }
      if (artifact_id.startsWith("herdr-steps:")) {
        return <button type="button" className="herdr-steps" onClick={() => {
          void loadDetail(artifact_id.slice("herdr-steps:".length)).catch(() => setActionErr("步骤读取失败，请重试。"));
        }}>{filename}</button>;
      }
      if (artifact_id.startsWith("herdr-visual:")) {
        const visualId = artifact_id.slice("herdr-visual:".length);
        const boundKey = activePaneKeyForAttachment;
        return (
          <HerdrVisualCard
            api={api}
            visualId={visualId}
            fallbackTitle={filename ?? undefined}
            visualsEnabled={caps.visuals}
            onSendPrompt={(promptText) => handleVisualPrompt(boundKey, promptText)}
          />
        );
      }
      return machineIdForAttachment ? (
        <HerdrImage api={api} machineId={machineIdForAttachment} path={artifact_id} onOpen={(url) => openLightbox(url, false)} />
      ) : null;
    },
    [activePaneKeyForAttachment, api, loadDetail, handleLoadOlder, loadingOlder, caps.visuals, handleVisualPrompt, machineIdForAttachment, openLightbox],
  );

  const emptyHero = useMemo(
    () => (
      // boundary-ok: 复用宿主 ConversationSurface 空态簇布局，与 Akashic 新会话同几何同排版
      <div className="home-state herdr-home-state">
        {/* boundary-ok: 复用宿主空态问候标题几何 */}
        <div className="home-hero herdr-home-hero">
          {/* boundary-ok: 复用宿主空态问候语字阶 */}
          <p className="home-hero__greeting herdr-home-hero__greeting">{timeOfDayGreeting()}</p>
          {/* boundary-ok: 复用宿主空态主标题字阶 */}
          <h1 className="home-hero__title herdr-home-hero__title">布置下一件事</h1>
        </div>
      </div>
    ),
    [],
  );

  const hideDesktopWorkbenchToggle = workbenchLayout.open && !workbenchNarrow && !workbenchLayout.maximized;

  const buildHeaderActions = useCallback(
    (compact: boolean, railCollapsed: boolean): ReactNode => {
      const items: SpaceHeaderActionItem[] = active
        ? [
            {
              id: "find",
              label: "在对话中查找",
              hint: "在对话中查找 (Ctrl/⌘F)",
              keys: "Control+F Meta+F",
              active: findOpen,
              icon: (
                <svg width="16" height="16" viewBox="0 0 16 16" fill="none" aria-hidden="true">
                  <path
                    fillRule="evenodd"
                    clipRule="evenodd"
                    d="M7.328 1.91C10.288 1.91 12.687 4.309 12.687 7.269C12.687 8.574 12.219 9.769 11.444 10.698L14.043 13.298C14.248 13.503 14.248 13.835 14.043 14.04C13.838 14.245 13.506 14.245 13.301 14.04L10.696 11.435C9.775 12.179 8.605 12.627 7.328 12.627C4.369 12.627 1.97 10.228 1.97 7.269C1.97 4.309 4.369 1.91 7.328 1.91ZM7.328 2.961C4.949 2.961 3.021 4.889 3.021 7.269C3.021 9.648 4.949 11.577 7.328 11.577C9.708 11.577 11.637 9.648 11.637 7.269C11.637 4.889 9.708 2.961 7.328 2.961Z"
                    fill="currentColor"
                  />
                </svg>
              ),
              onSelect: () => setFindOpen((v) => !v),
            },
            ...(!hideDesktopWorkbenchToggle
              ? [
                  {
                    id: "workbench",
                    label: workbenchLayout.open ? "收起工作台" : "工作台",
                    hint: workbenchLayout.open
                      ? "收起工作台"
                      : designAttention
                        ? "打开工作台 · 设计画布有新活动"
                        : "打开工作台",
                    active: workbenchLayout.open,
                    attention: !workbenchLayout.open && designAttention,
                    icon: (
                      <span
                        className="herdr-header-btn__icon"
                        aria-hidden="true"
                        dangerouslySetInnerHTML={{ __html: WORKBENCH_TOGGLE_SVG }}
                      />
                    ),
                    onSelect: () => {
                      if (workbenchLayout.open) {
                        updateWorkbenchLayout({ ...workbenchLayout, open: false, maximized: false });
                      } else if (designAttention) {
                        openWorkbenchTab("design", { toggle: false });
                      } else {
                        updateWorkbenchLayout({ ...workbenchLayout, open: true });
                      }
                    },
                  } satisfies SpaceHeaderActionItem,
                ]
              : []),
            {
              id: "refresh",
              label: "刷新当前会话",
              hint: "刷新当前会话",
              icon: (
                <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.75" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
                  <path d="M21 12a9 9 0 1 1-2.6-6.4L21 8" />
                  <path d="M21 3v5h-5" />
                </svg>
              ),
              onSelect: () => {
                const cur = activeRef.current;
                if (cur) {
                  paneCacheRef.current.delete(`${cur.machineId}/${cur.paneId}`);
                  void pollChat(cur, true);
                }
              },
            },
          ]
        : [];
      if (!active && !compact && !railCollapsed) return null;
      return (
        <SpaceHeaderActions
          compact={compact}
          actions={items}
          showNewButton={railCollapsed && Boolean(active)}
          newLabel="新会话"
          onNew={active ? () => handleStartNew(activeMeta?.machine.id, activeMeta?.project) : undefined}
        />
      );
    },
    [
      SpaceHeaderActions,
      active,
      activeMeta?.machine.id,
      activeMeta?.project,
      designAttention,
      findOpen,
      handleStartNew,
      hideDesktopWorkbenchToggle,
      openWorkbenchTab,
      pollChat,
      updateWorkbenchLayout,
      workbenchLayout,
    ],
  );

  const handleSendRef = useRef(handleSend);
  handleSendRef.current = handleSend;
  const stableSend = useCallback<ConversationSurfaceState["send"]>(
    (text, files) => handleSendRef.current(text, files),
    [],
  );

  const handleAnswerRef = useRef(handleAnswer);
  handleAnswerRef.current = handleAnswer;
  const stableAnswer = useCallback(
    (body: Parameters<typeof handleAnswer>[0]) => handleAnswerRef.current(body),
    [],
  );

  // 请求完成时用户可能已切到其他会话，只解除发起请求的窗格。
  const finishChange = useCallback((key: string) => {
    setChanges((prev) => {
      const next = { ...prev };
      delete next[key];
      return next;
    });
  }, []);

  const toolsSlot = useMemo(
    () =>
      active ? (
        <HerdrPaneModel
          key={surfaceId}
          catalog={catalog}
          harness={activeHarness}
          runner={activeMeta?.session.agent || ""}
          model={currentSettings?.model || activeMeta?.session.model || ""}
          effort={currentSettings?.effort || activeMeta?.session.effort || ""}
          speed={currentSettings?.speed || activeMeta?.session.speed}
          settings={currentSettings}
          permission={activeMeta?.session.permission || currentSettings?.permission}
          pendingModel={pendingModel ?? activeMeta?.session.pending_model}
          pendingPermission={pendingPermission ?? activeMeta?.session.pending_permission}
          running={isRunning}
          online={Boolean(activeMeta?.machine.online)}
          switching={Boolean(changing)}
          canRestart={readState === "ready" && (paneStatus === "idle" || paneStatus === "done")}
          refresh={triggerCatalogRefresh}
          changeSpeed={caps.codex_speed_switch ? async (speed) => {
            const reqKey = `${active.machineId}/${active.paneId}`;
            setChanges((prev) => ({ ...prev, [reqKey]: "speed" }));
            setActionErr("");
            try {
              const result = await api.restartSession(active.machineId, active.paneId, speed);
              if (!result.ok || result.speed !== speed) throw new Error("未确认 Codex 速度，请刷新会话查看。");
              setPaneSettings((prev) => ({ ...prev, [reqKey]: { ...prev[reqKey], speed } }));
              void loadFleet(true);
            } catch (e) {
              if (activeKeyRef.current === reqKey) setActionErr(e instanceof Error ? e.message : String(e));
            } finally {
              finishChange(reqKey);
            }
          } : undefined}
          apply={async (model, effort) => {
            const reqKey = `${active.machineId}/${active.paneId}`;
            setChanges((prev) => ({ ...prev, [reqKey]: "model" }));
            setActionErr("");
            try {
              const result = await api.setSessionModel(active.machineId, active.paneId, model, effort);
              if (result.queued) {
                if (activeKeyRef.current === reqKey) setPendingModel({ model: result.model, effort: result.effort });
              } else {
                if (activeKeyRef.current === reqKey) setPendingModel(null);
                setPaneSettings((previous) => ({
                  ...previous,
                  [reqKey]: { ...previous[reqKey], model: result.model, effort: result.effort },
                }));
              }
            } catch (e) {
              if (activeKeyRef.current === reqKey) setActionErr(e instanceof Error ? e.message : String(e));
            } finally {
              finishChange(reqKey);
            }
          }}
          onChangePermission={async (mode) => {
            const reqKey = `${active.machineId}/${active.paneId}`;
            setChanges((prev) => ({ ...prev, [reqKey]: "permission" }));
            setActionErr("");
            try {
              const res = await api.setPermissionMode(active.machineId, active.paneId, mode);
              if (res.queued) {
                if (activeKeyRef.current === reqKey) setPendingPermission(res.permission);
              } else if (res.applied) {
                if (activeKeyRef.current === reqKey) setPendingPermission(null);
                setPaneSettings((previous) => ({ ...previous, [reqKey]: { ...previous[reqKey], permission: res.permission } }));
              } else if (activeKeyRef.current === reqKey) {
                setPendingPermission(null);
                setActionErr(res.note || "当前会话尚无法原位切换审批模式");
              }
              void loadFleet(false);
            } catch (e) {
              if (activeKeyRef.current === reqKey) setActionErr(e instanceof Error ? e.message : String(e));
            } finally {
              finishChange(reqKey);
            }
          }}
          onCompact={async () => {
            try {
              await api.compactSession(active.machineId, active.paneId);
              void pollChat(active, false);
            } catch (e) {
              setActionErr(e instanceof Error ? e.message : String(e));
            }
          }}
        />
      ) : (
        <HerdrTools
          fleet={fleet}
          catalog={catalog}
          selection={selection}
          change={setSelection}
          addProject={setNewProjectMachine}
          openMachines={handleOpenMachines}
          refresh={triggerCatalogRefresh}
        />
      ),
    [
      active,
      activeHarness,
      activeMeta,
      api,
      catalog,
      caps.codex_speed_switch,
      changing,
      paneStatus,
      readState,
      currentSettings,
      finishChange,
      fleet,
      handleOpenMachines,
      isRunning,
      loadFleet,
      pendingModel,
      pendingPermission,
      pollChat,
      selection,
      surfaceId,
      triggerCatalogRefresh,
    ],
  );

  const aboveComposer = useMemo(
    () =>
      approval || pendingModel || pendingPermission ? (
        <div className="herdr-above-composer">
          {pendingModel ? <PendingModelBanner pending={pendingModel} /> : null}
          {pendingPermission ? (
            <PendingPermissionBanner
              label={permissionLabel(pendingPermission, activeMeta?.session.agent || modelRunner, activeHarness)}
            />
          ) : null}
          {approval ? (
            <ApprovalCard
              key={`${surfaceId}/${approval.fingerprint}`}
              approval={approval}
              busy={busyAnswer}
              shortcutsEnabled={!(workbenchLayout.open && (workbenchLayout.maximized || workbenchNarrow))}
              onAnswer={stableAnswer}
              onRefresh={active ? () => void pollChat(active, true) : undefined}
              onOpenTerminal={active ? () => openWorkbenchTab("terminal") : undefined}
            />
          ) : null}
        </div>
      ) : undefined,
    [
      active,
      activeHarness,
      activeMeta?.session.agent,
      approval,
      busyAnswer,
      modelRunner,
      openWorkbenchTab,
      pendingModel,
      pendingPermission,
      pollChat,
      stableAnswer,
      surfaceId,
      workbenchLayout.maximized,
      workbenchLayout.open,
      workbenchNarrow,
    ],
  );

  const afterMessages = useMemo(
    () => (
      <>
        {active && changedFiles.files.length > 0 ? (
          <ChangedFilesBar
            summary={changedFiles}
            onOpenInWorkbench={(path) => openWorkbenchTab("git", { diffFile: path })}
          />
        ) : null}
      </>
    ),
    [active, changedFiles, openWorkbenchTab],
  );

  const machineOnline = Boolean(machine?.online);
  const surfaceSubtitle = activeMeta
    ? `${activeMeta.machine.label} / ${activeMeta.project.label}${activeMeta.project.branch ? ` (${activeMeta.project.branch})` : ""}`
    : undefined;
  const surfaceSendProblem = changing === "model" || changing === "speed"
    ? (changing === "speed" ? "正在切换速度并续接原对话…" : "正在切换模型，请稍候…")
    : changing === "permission"
      ? "正在应用审批模式，请稍候…"
      : machine && !machine.online
        ? "机器未连接"
        : active
          ? readState === "unavailable"
            ? "暂无法读取该会话，请刷新或查看终端。"
            : undefined
          : catalog && catalog.state !== "ready" && catalog.state !== "unsupported"
            ? catalogProblem(catalog)
            : undefined;
  const surfaceWaiting = active
    ? readState === "loading"
      ? "正在读取消息…"
      : readState === "unavailable"
        ? "无法读取对话记录"
        : "正在等待结构化消息…"
    : undefined;
  const surfaceCanSend =
    !changing &&
    (active ? machineOnline && !(paneStatus === "blocked" && Boolean(approval)) && readState !== "unavailable" : canStart);

  const manualHistory = items[0]?.history_gap;
  const surfaceState = useMemo<ConversationSurfaceState>(
    () => ({
      id: surfaceId,
      messages: timeline,
      busy: isRunning,
      stopping,
      canSend: surfaceCanSend,
      send: stableSend,
      onSteer: active && isRunning ? handleSteer : undefined,
      stop: active && paneStatus === "working" ? handleStop : undefined,
      hasOlder: Boolean(active && hasOlder),
      loadingOlder,
      onLoadOlder: active && !manualHistory ? handleLoadOlder : undefined,
      turns: active ? turnAnchors : undefined,
      findOpen: Boolean(active && findOpen),
      onCloseFind: handleCloseFind,
      suggestProviders,
      waiting: surfaceWaiting,
      emptyState: emptyHero,
      sendProblem: surfaceSendProblem,
      error: actionErr || undefined,
      attachmentAccept: "image/*",
      attachmentMaxBytes: 20 * 1024 * 1024,
      loadToolResult,
      renderAttachment,
      markdownImages,
      title: sessionTitle,
      subtitle: surfaceSubtitle,
      tools: toolsSlot,
      aboveComposer,
      afterMessages,
    }),
    [
      aboveComposer,
      actionErr,
      active,
      afterMessages,
      emptyHero,
      findOpen,
      handleCloseFind,
      handleLoadOlder,
      manualHistory,
      handleSteer,
      handleStop,
      hasOlder,
      isRunning,
      loadingOlder,
      paneStatus,
      loadToolResult,
      renderAttachment,
      markdownImages,
      sessionTitle,
      stableSend,
      stopping,
      suggestProviders,
      surfaceCanSend,
      surfaceId,
      surfaceSendProblem,
      surfaceSubtitle,
      surfaceWaiting,
      timeline,
      toolsSlot,
      turnAnchors,
    ],
  );

  return (
    <ChatSpaceShell
      className="herdr-root"
      sidebarLabel="Herdr 多机器会话"
      renderSidebar={({ inDrawer, closeDrawer, afterClose }) => (
        <HerdrSidebar
          inDrawer={inDrawer}
          fleet={fleet}
          spaces={spaces}
          railActions={railActions}
          selectedKey={selectedKey}
          prMap={prMap}
          archivedItems={archivedItems}
          onLoadArchived={handleLoadArchived}
          onSearchRemote={handleSearchRemote}
          onNewSession={handleStartNew}
          onSelectSession={handleSelectSession}
          onCloseSession={handleCloseSessionProp}
          onPinSession={handlePinSession}
          onMuteSession={handleMuteSession}
          onRenameSession={handleRenameSession}
          onArchiveSession={handleArchiveSessionProp}
          onRestartSession={handleRestartSession}
          onPeekScreen={handlePeekScreen}
          onOpenNewProject={handleOpenNewProject}
          onOpenMachines={handleOpenMachines}
          onRefresh={handleRefreshFleet}
          onCloseDrawer={closeDrawer}
          onAfterCloseDrawer={afterClose}
        />
      )}
    >
      {({ navigationTrigger, compact, rail }) => (
        <>
          <div
            ref={workspaceRef}
            className={`herdr-workspace${active && activeMeta && workbenchLayout.open ? " is-tools-open" : ""}${active && activeMeta && workbenchLayout.open && workbenchLayout.maximized ? " is-tools-maximized" : ""}`}
          >
            <SharedConversation
              state={surfaceState}
              navigation={navigationTrigger}
              buildHeaderActions={buildHeaderActions} compact={compact} collapsed={rail.collapsed}
            />

            {active && activeMeta ? (
              <HerdrWorkbench
                key={`${activeMeta.machine.id}:${activeMeta.session.pane_id}:${activeMeta.project.cwd || activeMeta.session.cwd}`}
                api={api}
                workspaceRef={workspaceRef}
                machine={activeMeta.machine}
                project={activeMeta.project}
                session={activeMeta.session}
                layout={workbenchLayout}
                onChangeLayout={updateWorkbenchLayout}
                visualsEnabled={caps.visuals}
                designEnabled={caps.design}
                onRevealDesign={handleRevealDesign}
                focusFile={focusFile}
                focusDiffFile={focusDiffFile}
                onClearFocusFile={() => setFocusFile(null)}
                onClearFocusDiffFile={() => setFocusDiffFile(null)}
                onOpenImage={openLightbox}
                onFleetChanged={() => void loadFleet(true)}
                onSendRef={handleInsertRefToComposer}
                onNarrowChange={setWorkbenchNarrow}
              />
            ) : null}
          </div>

          {undoToast ? (
            <div className="herdr-undo-toast" role="status">
              <span>{undoToast.label}</span>
              <button
                type="button"
                onClick={() => {
                  window.clearTimeout(undoTimerRef.current);
                  void handleArchiveSession(undoToast.machineId, undoToast.paneId, false);
                }}
              >
                撤销
              </button>
            </div>
          ) : null}

          {previewLightbox ? (
            <div className="herdr-modal-scrim" role="dialog" aria-modal="true" aria-label="图片预览" onClick={closeLightbox}>
              <img className="herdr-lightbox-img" src={previewLightbox.url} alt="放大预览" />
            </div>
          ) : null}

          {machinesModalOpen && (
            <MachineManagerDialog
              api={api}
              machines={fleet?.machines ?? []}
              onClose={() => setMachinesModalOpen(false)}
              onChanged={() => void loadFleet(true)}
            />
          )}

          {newProjectMachine && (
            <NewProjectDialog
              api={api}
              machine={newProjectMachine}
              machines={fleet?.machines}
              recentDirsByMachine={fleet?.recent_dirs}
              worktreePrefs={fleet?.worktree_prefs}
              onClose={() => setNewProjectMachine(null)}
              onCreated={(picked) => {
                if (picked) {
                  setSelection((prev) => ({
                    ...selectMachine(prev, picked.machineId),
                    cwd: picked.cwd,
                    worktreeBranch: picked.worktreeBranch,
                  }));
                }
                void loadFleet(true);
              }}
            />
          )}
        </>
      )}
    </ChatSpaceShell>
  );
}

export function activate(ctx: WebHostContextV1): WebUiDisposer {
  const api = new HerdrApi(ctx);
  const statusBus = new StatusBus(api);

  // 空间打开时由 WS 驱动；未打开时也为侧栏徽标保留低频对账。
  let statusTimer = 0;
  const onVisibility = () => {
    window.clearInterval(statusTimer);
    if (document.hidden) return;
    void statusBus.refresh(false);
    statusTimer = window.setInterval(statusBus.poll, 60_000);
  };
  document.addEventListener("visibilitychange", onVisibility);
  onVisibility();

  const disposePage = ctx.ui.inject("shell.pages.v1", (mount) =>
    mount.register({
      id: "herdr",
      order: 20,
      label: "Herdr",
      route: "herdr",
      iconSvg: HERDR_ICON_SVG,
      presentation: "space",
      subscribeStatus: statusBus.subscribe,
      render(host: HTMLElement, _view?: unknown, rawProps?: unknown) {
        const props = (rawProps ?? {}) as ShellPropsLike;
        // COMPAT_V3_BRIDGE
        if (!ctx.factories || !ctx.factories.has("space.sidebar.v1")) {
          host.textContent = "Herdr 需要更新界面插件，请运行 pkg upgrade ui conversation-ui。";
          return () => host.replaceChildren();
        }
        const factories = bindSpaceFactories(ctx.factories);
        const root = createRoot(host);
        root.render(
          <SpaceFactories.Provider value={factories}>
          <HerdrSpaceApp
            api={api}
            statusBus={statusBus}
            railActions={props.railActions ?? []}
            spaces={props.spaces}
          />
          </SpaceFactories.Provider>,
        );
        return () => root.unmount();
      },
    }),
  );

  return () => {
    document.removeEventListener("visibilitychange", onVisibility);
    window.clearInterval(statusTimer);
    disposePage();
    statusBus.dispose();
    api.dispose();
  };
}

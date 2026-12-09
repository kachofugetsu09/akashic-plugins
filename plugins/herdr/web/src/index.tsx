/** Herdr 空间页面入口：向 shell.pages.v1 注册 space 页面，联动 WS 实时流、增量 Transcript 与空间状态角标。 */
import { useCallback, useEffect, useMemo, useLayoutEffect, useRef, useState } from "react";
import { createRoot } from "react-dom/client";
import type { WebHostContextV1, WebUiDisposer } from "@akashic/web-ui-v1";
import "./style.css";
import { HerdrApi } from "./api";
import * as chatApp from "@akashic/chat-app-v1";
import type { ConversationSurfaceState } from "@akashic/chat-app-v1";
import { ApprovalCard, HerdrImage } from "./chat-view";
import { toTimeline } from "./timeline";
import { catalogProblem, HerdrPaneModel, HerdrTools, type NewSessionSelection } from "./composer";
import { MachineManagerDialog, NewProjectDialog } from "./machine-dialog";
import { HERDR_ICON_SVG, HerdrSidebar } from "./sidebar";
import type {
  BlockedApproval,
  ChatItem,
  FleetSnapshot,
  HerdrMachineMeta,
  HerdrProjectMeta,
  HerdrSessionMeta,
  RailActionLike,
  SpacesControl,
  SpaceStatus,
  ModelCatalog,
} from "./types";

function SharedConversation({ state }: { state: ConversationSurfaceState }) {
  const host = useRef<HTMLDivElement>(null);
  const mounted = useRef<ReturnType<typeof chatApp.mountConversationSurface> | null>(null);
  useLayoutEffect(() => {
    const root = host.current;
    if (!root || typeof chatApp.mountConversationSurface !== "function") return;
    const view = chatApp.mountConversationSurface(root);
    mounted.current = view;
    return () => { mounted.current = null; queueMicrotask(() => view.dispose()); };
  }, []);
  useLayoutEffect(() => { mounted.current?.update(state); }, [state]);
  return <div className="herdr-stage" ref={host}>{typeof chatApp.mountConversationSurface !== "function" ? <p role="status">此版本需要更新 Akashic Core 才能显示对话。</p> : null}</div>;
}

interface ShellPropsLike {
  railActions?: readonly RailActionLike[];
  spaces?: SpacesControl;
}

class StatusBus {
  private current: SpaceStatus = {};
  private listeners = new Set<(s: SpaceStatus) => void>();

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
  const [fleet, setFleet] = useState<FleetSnapshot | null>(null);
  const [active, setActive] = useState<ActivePaneRef | null>(null);
  const [items, setItems] = useState<ChatItem[]>([]);
  const [approval, setApproval] = useState<BlockedApproval | null>(null);
  const [catalogResult, setCatalog] = useState<{key: string; result: ModelCatalog} | null>(null);
  const [catalogGeneration, refreshCatalog] = useState(0);
  const [optimistic, setOptimistic] = useState<{ target: string; item: ChatItem; knownIds: Set<string> } | null>(null);
  const [readState, setReadState] = useState<"loading" | "ready" | "unavailable">("loading");
  const [paneStatus, setPaneStatus] = useState("idle");
  const [busySend, setBusySend] = useState(false);
  const [busyAnswer, setBusyAnswer] = useState(false);
  const [machinesModalOpen, setMachinesModalOpen] = useState(false);
  const [newProjectMachine, setNewProjectMachine] = useState<HerdrMachineMeta | null>(null);
  const [mobileOpen, setMobileOpen] = useState(false);
  const [actionErr, setActionErr] = useState("");
  const [previewImage, setPreviewImage] = useState("");
  const [paneModels, setPaneModels] = useState<Record<string, string>>({});
  const [switchingModel, setSwitchingModel] = useState(false);
  const [selection, setSelection] = useState<NewSessionSelection>({
    machineId: "local",
    workspaceId: "",
    cwd: "",
    worktreeBranch: "",
    agentKind: "codex",
    model: "",
    effort: "",
    permission: "ask",
  });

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
  const modelRunner = active ? activeMeta?.session.agent === "codex" ? "codex" : "" : selection.agentKind;
  const catalogKey = `${modelMachine}/${modelRunner}/${catalogGeneration}`;
  const catalog = catalogResult?.key === catalogKey ? catalogResult.result : null;
  const hasFleet = Boolean(fleet);
  useEffect(() => {
    if (!hasFleet || !modelRunner) return;
    let cancelled = false;
    void api.models(modelMachine, modelRunner).then((result) => {
      if (!cancelled) setCatalog({ key: catalogKey, result });
    }).catch(() => {
      if (!cancelled) setCatalog({ key: catalogKey, result: { state: "unavailable", models: [] } });
    });
    return () => { cancelled = true; };
  }, [api, catalogKey, modelMachine, modelRunner, hasFleet]);

  const offsetRef = useRef(0);
  const transcriptPathRef = useRef<string | null>(null);
  const activeKeyRef = useRef("");
  const activeRef = useRef<ActivePaneRef | null>(null);
  activeRef.current = active;
  const pollGenRef = useRef(0);
  const pollInFlightRef = useRef(false);
  const paneClosedRef = useRef(false);

  const loadFleet = useCallback(
    async (refresh = false) => {
      try {
        const snap = await api.fleet(refresh);
        setFleet(snap);
        statusBus.publish({
          alert: snap.blocked_count > 0,
          live: snap.working_count > 0,
          summary:
            snap.blocked_count > 0
              ? `${snap.blocked_count} 待确认`
              : snap.working_count > 0
                ? `${snap.working_count} 运行中`
                : undefined,
        });
        setSelection((prev) => {
          const m = snap.machines.find((x) => x.id === prev.machineId) ?? snap.machines[0];
          if (!m) return prev;
          const p = m.projects.find((x) => x.workspace_id === prev.workspaceId) ?? m.projects[0];
          return {
            ...prev,
            machineId: m.id,
            workspaceId: p?.workspace_id ?? "",
            cwd: p?.cwd ?? prev.cwd,
          };
        });
      } catch {
        // 离线时维持现有视图，由下次事件/刷新恢复
      }
    },
    [api, statusBus],
  );

  const pollChat = useCallback(
    async (target: ActivePaneRef, reset = false) => {
      const key = `${target.machineId}/${target.paneId}`;
      if (!reset && (pollInFlightRef.current || paneClosedRef.current)) return;
      const gen = reset ? ++pollGenRef.current : pollGenRef.current;
      pollInFlightRef.current = true;
      if (reset) {
        offsetRef.current = 0;
        transcriptPathRef.current = null;
        paneClosedRef.current = false;
        setActionErr("");
        setItems([]);
        setApproval(null);
        setReadState("loading");
        setPaneStatus("idle");
      }
      try {
        const res = await api.chat(target.machineId, target.paneId, reset ? 0 : offsetRef.current);
        if (activeKeyRef.current !== key || pollGenRef.current !== gen) return;
        const pathSwitched =
          Boolean(res.transcript_path) &&
          transcriptPathRef.current !== null &&
          res.transcript_path !== transcriptPathRef.current;
        if (pathSwitched) {
          transcriptPathRef.current = res.transcript_path;
          offsetRef.current = 0;
          const fresh = await api.chat(target.machineId, target.paneId, 0);
          if (activeKeyRef.current !== key || pollGenRef.current !== gen) return;
          offsetRef.current = fresh.offset;
          setPaneStatus(fresh.status);
          setApproval(fresh.approval);
          setReadState("ready");
          setItems([...fresh.items]);
          return;
        }
        if (res.transcript_path) transcriptPathRef.current = res.transcript_path;
        offsetRef.current = res.offset;
        setPaneStatus(res.status);
        setApproval(res.approval);
        setReadState("ready");
        if (res.reset || res.items.length > 0) {
          setItems((prev) => {
            const next = reset || res.reset ? [] : [...prev];
            const indexById = new Map<string, number>();
            next.forEach((existing, idx) => indexById.set(existing.id, idx));
            for (const item of res.items) {
              const found = indexById.get(item.id);
              if (found !== undefined) {
                next[found] = item;
              } else {
                indexById.set(item.id, next.length);
                next.push(item);
              }
            }
            return next;
          });
        }
      } catch (err) {
        if (activeKeyRef.current !== key || pollGenRef.current !== gen) return;
        setReadState("unavailable");
        const status = (err as { status?: number })?.status;
        if (status === 404) {
          paneClosedRef.current = true;
          setApproval(null);
          setActionErr("该窗格已关闭，已停止轮询。");
        }
      } finally {
        if (pollGenRef.current === gen) {
          pollInFlightRef.current = false;
        }
      }
    },
    [api],
  );

  useEffect(() => {
    void loadFleet(true);
  }, [loadFleet]);

  useEffect(() => {
    let closed = false;
    let ws: WebSocket | null = null;
    let timer = 0;
    const connect = () => {
      if (closed) return;
      try {
        ws = new WebSocket(api.eventsUrl());
        ws.onmessage = (ev) => {
          try {
            const msg = JSON.parse(String(ev.data)) as { type?: string };
            if (msg.type === "ping") return;
          } catch {
            return;
          }
          void loadFleet(false);
          if (activeRef.current && !paneClosedRef.current) void pollChat(activeRef.current, false);
        };
        ws.onclose = () => {
          if (!closed) timer = window.setTimeout(connect, 2500);
        };
      } catch {
        if (!closed) timer = window.setTimeout(connect, 3000);
      }
    };
    connect();
    return () => {
      closed = true;
      window.clearTimeout(timer);
      ws?.close();
    };
  }, [api, loadFleet, pollChat]);

  useEffect(() => {
    if (!active) {
      activeKeyRef.current = "";
      return;
    }
    activeKeyRef.current = `${active.machineId}/${active.paneId}`;
    void pollChat(active, true);
    const interval = window.setInterval(() => {
      void pollChat(active, false);
    }, 1500);
    return () => window.clearInterval(interval);
  }, [active, pollChat]);

  const handleStartNew = (machineId?: string, project?: HerdrProjectMeta) => {
    setActive(null);
    setItems([]);
    setOptimistic(null);
    setActionErr("");
    if (machineId) {
      setSelection((prev) => ({
        ...prev,
        machineId,
        workspaceId: project?.workspace_id ?? (prev.machineId === machineId ? prev.workspaceId : ""),
        cwd: project?.cwd ?? (prev.machineId === machineId ? prev.cwd : ""),
        model: prev.machineId === machineId ? prev.model : "",
        effort: prev.machineId === machineId ? prev.effort : "",
      }));
    }
  };

  const handleSelectSession = (machine: HerdrMachineMeta, project: HerdrProjectMeta, session: HerdrSessionMeta) => {
    setItems([]);
    setOptimistic(null);
    setActive({ machineId: machine.id, workspaceId: project.workspace_id, paneId: session.pane_id });
  };

  const handleCloseSession = async (machineId: string, paneId: string) => {
    try {
      await api.closeSession(machineId, paneId);
      if (activeRef.current?.machineId === machineId && activeRef.current?.paneId === paneId) {
        handleStartNew(machineId);
      }
      await loadFleet(true);
    } catch (e) {
      setActionErr(e instanceof Error ? e.message : String(e));
    }
  };

  const selectedKey = active ? `${active.machineId}/${active.paneId}` : null;
  const surfaceId = selectedKey ? `herdr:${selectedKey}` : `new:herdr:${selection.machineId}/${selection.workspaceId}`;
  const chosenModel = catalog?.models.some(({id}) => id === selection.model) ? selection.model : "";
  const handleSend: ConversationSurfaceState["send"] = async (text, files) => {
    setBusySend(true);
    setActionErr("");
    setOptimistic({ target: surfaceId, knownIds: new Set(items.map(({ id }) => id)), item: {
      id: crypto.randomUUID(), kind: "user", text, time: new Date().toISOString(),
    } });
    try {
      const machineId = active?.machineId ?? selection.machineId;
      const imagePaths: string[] = [];
      for (const file of files) {
        if (!file.mediaType?.startsWith("image/") || !file.url) throw new Error("Herdr 仅支持图片附件。");
        const blob = await (await fetch(file.url)).blob();
        imagePaths.push((await api.uploadImage(machineId, new File([blob], file.filename ?? "image.png", { type: file.mediaType }))).path);
      }
      if (!active) {
        const res = await api.createSession({
          machine_id: selection.machineId, workspace_id: selection.workspaceId, cwd: selection.cwd,
          worktree_branch: selection.worktreeBranch, agent_kind: selection.agentKind, model: chosenModel,
          effort: selection.effort, permission: selection.permission, prompt: text, image_paths: imagePaths,
        });
        const key = `${res.machine_id}/${res.pane_id}`;
        const id = `herdr:${key}`;
        setPaneModels((previous) => ({ ...previous, [key]: chosenModel }));
        if (!activeRef.current) {
          setOptimistic((prev) => prev?.target === surfaceId ? { ...prev, target: id } : prev);
          setActive({ machineId: res.machine_id, workspaceId: res.workspace_id, paneId: res.pane_id });
        }
        void loadFleet(true);
        return id;
      }
      await api.sendPrompt(active.machineId, active.paneId, text, imagePaths);
      void pollChat(active, false);
      return undefined;
    } catch (issue) {
      setOptimistic((prev) => prev?.target === surfaceId ? null : prev);
      throw issue;
    } finally {
      setBusySend(false);
    }
  };

  const handleAnswer = async (body: { option?: number; text?: string; cancel?: boolean; expected_fingerprint?: string }) => {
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

  const pendingVisible = optimistic && optimistic.target === surfaceId && !items.some((item) => item.kind === "user" && !optimistic.knownIds.has(item.id));
  const isRunning = busySend || paneStatus === "working";
  const modelDisabled = isRunning || switchingModel || busyAnswer || paneStatus === "blocked" || !activeMeta?.machine.online;
  const timeline = useMemo(() => toTimeline(pendingVisible ? [...items, optimistic.item] : items, surfaceId, isRunning),
    [items, optimistic, pendingVisible, surfaceId, isRunning]);
  const machine = fleet?.machines.find(({ id }) => id === (active?.machineId ?? selection.machineId));
  const canStart = Boolean(machine?.online) && (catalog?.state === "ready" || catalog?.state === "unsupported");

  return (
    <div className="herdr-root">
      <HerdrSidebar
        fleet={fleet}
        spaces={spaces}
        railActions={railActions}
        selectedKey={selectedKey}
        onNewSession={handleStartNew}
        onSelectSession={handleSelectSession}
        onCloseSession={(m, p) => void handleCloseSession(m, p)}
        onOpenNewProject={(m) => setNewProjectMachine(m)}
        onOpenMachines={() => setMachinesModalOpen(true)}
        onRefresh={() => void loadFleet(true)}
        mobileOpen={mobileOpen}
        onCloseMobile={() => setMobileOpen(false)}
      />

      <SharedConversation state={{
        id: surfaceId, messages: timeline, busy: isRunning, canSend: !isRunning && !switchingModel && (active ? Boolean(machine?.online) && paneStatus !== "blocked" && readState !== "unavailable" : canStart),
        send: handleSend,
        stop: active && paneStatus === "working" ? () => { void api.sendKeys(active.machineId, active.paneId, ["ctrl+c"]).catch((e) => setActionErr(String(e))); } : undefined,
        waiting: active ? readState === "loading" ? "正在读取消息…" : readState === "unavailable" ? "无法读取对话记录" : "正在等待结构化消息…" : undefined,
        sendProblem: !active ? machine && !machine.online ? "机器未连接" : catalog?.state !== "ready" ? catalogProblem(catalog) : undefined : undefined,
        error: actionErr || undefined, attachmentAccept: "image/*",
        renderAttachment: ({ artifact_id }) => machine ? <HerdrImage api={api} machineId={machine.id} path={artifact_id} onOpen={setPreviewImage} /> : null,
        title: activeMeta?.session.title || activeMeta?.session.agent || (active ? "新对话" : "新会话"),
        subtitle: activeMeta ? `${activeMeta.machine.label} / ${activeMeta.project.label}` : undefined,
        navigation:
          <button type="button" className="herdr-icon-btn herdr-mobile-menu-btn" aria-label="打开侧栏" onClick={() => setMobileOpen(true)}>
            <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.75" aria-hidden="true"><path d="M4 6h16M4 12h16M4 18h16"/></svg>
          </button>,
        tools: active ? <HerdrPaneModel
          key={surfaceId} catalog={catalog} runner={activeMeta?.session.agent || ""}
          model={selectedKey ? paneModels[selectedKey] ?? "" : ""} disabled={modelDisabled}
          refresh={() => refreshCatalog((n) => n + 1)} apply={async (model, effort) => {
            setSwitchingModel(true);
            try {
              const result = await api.setSessionModel(active.machineId, active.paneId, model, effort);
              const key = `${active.machineId}/${active.paneId}`;
              setPaneModels((previous) => ({ ...previous, [key]: result.model }));
            } finally {
              setSwitchingModel(false);
            }
          }}
        /> : <HerdrTools fleet={fleet} catalog={catalog} selection={selection}
          change={setSelection} addProject={setNewProjectMachine} refresh={() => refreshCatalog((n) => n + 1)} />,
        afterMessages: approval ? <ApprovalCard key={approval.fingerprint} approval={approval} busy={busyAnswer} onAnswer={handleAnswer} /> : null,
      }} />
      {previewImage ? <div className="herdr-modal-scrim" role="dialog" aria-modal="true" aria-label="图片预览" onClick={() => setPreviewImage("")}>
        <img className="herdr-lightbox-img" src={previewImage} alt="放大预览" />
      </div> : null}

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
          onClose={() => setNewProjectMachine(null)}
          onCreated={() => void loadFleet(true)}
        />
      )}
    </div>
  );
}

export function activate(ctx: WebHostContextV1): WebUiDisposer {
  const api = new HerdrApi(ctx);
  const statusBus = new StatusBus();

  // 页面未打开前也先探一次状态，让 Akashic 侧栏里的 1×1 Herdr 格能点亮待确认红点。
  let statusTimer = 0;
  const pollStatus = async () => {
    try {
      const snap = await api.fleet(false);
      statusBus.publish({
        alert: snap.blocked_count > 0,
        live: snap.working_count > 0,
        summary: snap.blocked_count > 0 ? `${snap.blocked_count} 待确认` : snap.working_count > 0 ? `${snap.working_count} 运行中` : undefined,
      });
    } catch {
      // 忽略静默轮询失败
    }
  };
  void pollStatus();
  statusTimer = window.setInterval(() => void pollStatus(), 10_000);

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
        const root = createRoot(host);
        root.render(
          <HerdrSpaceApp
            api={api}
            statusBus={statusBus}
            railActions={props.railActions ?? []}
            spaces={props.spaces}
          />,
        );
        return () => root.unmount();
      },
    }),
  );

  return () => {
    window.clearInterval(statusTimer);
    disposePage();
    api.dispose();
  };
}

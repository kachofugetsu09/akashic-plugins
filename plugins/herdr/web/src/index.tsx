/** Herdr 空间页面入口：向 shell.pages.v1 注册 space 页面，联动 WS 实时流、增量 Transcript 与空间状态角标。 */
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { createRoot } from "react-dom/client";
import type { WebHostContextV1, WebUiDisposer } from "@akashic/web-ui-v1";
import "./style.css";
import { HerdrApi } from "./api";
import { HerdrChatView } from "./chat-view";
import { HerdrComposer, type NewSessionSelection } from "./composer";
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
  UploadedImage,
} from "./types";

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
  const [fallbackText, setFallbackText] = useState("");
  const [paneStatus, setPaneStatus] = useState("idle");
  const [rawOpen, setRawOpen] = useState(false);
  const [rawText, setRawText] = useState("");
  const [busySend, setBusySend] = useState(false);
  const [busyAnswer, setBusyAnswer] = useState(false);
  const [machinesModalOpen, setMachinesModalOpen] = useState(false);
  const [newProjectMachine, setNewProjectMachine] = useState<HerdrMachineMeta | null>(null);
  const [mobileOpen, setMobileOpen] = useState(false);
  const [actionErr, setActionErr] = useState("");
  const [selection, setSelection] = useState<NewSessionSelection>({
    machineId: "local",
    workspaceId: "",
    cwd: "",
    worktreeBranch: "",
    agentKind: "codex",
    model: "gpt-6-luna",
    effort: "medium",
    permission: "ask",
  });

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
        setFallbackText("");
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
          setFallbackText(fresh.fallback_text || "");
          setItems([...fresh.items]);
          return;
        }
        if (res.transcript_path) transcriptPathRef.current = res.transcript_path;
        offsetRef.current = res.offset;
        setPaneStatus(res.status);
        setApproval(res.approval);
        setFallbackText(res.fallback_text || "");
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
    setRawOpen(false);
    setRawText("");
    void pollChat(active, true);
    const interval = window.setInterval(() => {
      void pollChat(active, false);
    }, 1500);
    return () => window.clearInterval(interval);
  }, [active, pollChat]);

  useEffect(() => {
    if (!rawOpen || !active) return;
    let cancelled = false;
    const fetchScreen = async () => {
      try {
        const res = await api.screen(active.machineId, active.paneId, 140);
        if (!cancelled) setRawText(res.text);
      } catch {
        // 忽略读取失败
      }
    };
    void fetchScreen();
    const t = window.setInterval(() => void fetchScreen(), 2000);
    return () => {
      cancelled = true;
      window.clearInterval(t);
    };
  }, [api, rawOpen, active]);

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

  const handleStartNew = (machineId?: string, project?: HerdrProjectMeta) => {
    setActive(null);
    if (machineId) {
      setSelection((prev) => ({
        ...prev,
        machineId,
        workspaceId: project?.workspace_id ?? prev.workspaceId,
        cwd: project?.cwd ?? prev.cwd,
      }));
    }
  };

  const handleSelectSession = (machine: HerdrMachineMeta, project: HerdrProjectMeta, session: HerdrSessionMeta) => {
    setActive({ machineId: machine.id, workspaceId: project.workspace_id, paneId: session.pane_id });
  };

  const handleCloseSession = async (machineId: string, paneId: string) => {
    try {
      await api.closeSession(machineId, paneId);
      if (activeRef.current?.machineId === machineId && activeRef.current?.paneId === paneId) {
        setActive(null);
      }
      await loadFleet(true);
    } catch (e) {
      setActionErr(e instanceof Error ? e.message : String(e));
    }
  };

  const handleSend = async (text: string, images: UploadedImage[]) => {
    setBusySend(true);
    setActionErr("");
    try {
      const imagePaths = images.map((i) => i.path);
      if (!active) {
        const res = await api.createSession({
          machine_id: selection.machineId,
          workspace_id: selection.workspaceId,
          cwd: selection.cwd,
          worktree_branch: selection.worktreeBranch,
          agent_kind: selection.agentKind,
          model: selection.model,
          effort: selection.effort,
          permission: selection.permission,
          prompt: text,
          image_paths: imagePaths,
        });
        await loadFleet(true);
        setActive({ machineId: res.machine_id, workspaceId: res.workspace_id, paneId: res.pane_id });
      } else {
        await api.sendPrompt(active.machineId, active.paneId, text, imagePaths);
        await pollChat(active, false);
      }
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

  const selectedKey = active ? `${active.machineId}/${active.paneId}` : null;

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

      <main className="herdr-stage">
        <header className="herdr-stage-bar">
          <div className="herdr-stage-crumb">
            <button
              type="button"
              className="herdr-icon-btn herdr-mobile-menu-btn"
              onClick={() => setMobileOpen(true)}
              aria-label="打开侧栏"
            >
              <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" aria-hidden="true">
                <path d="M4 7h16M4 12h16M4 17h16" strokeLinecap="round" />
              </svg>
            </button>
            {activeMeta ? (
              <>
                <span>{activeMeta.machine.label}</span>
                <span aria-hidden="true">/</span>
                <span>{activeMeta.project.label}</span>
                <span aria-hidden="true">/</span>
                <strong>{activeMeta.session.title || activeMeta.session.agent}</strong>
              </>
            ) : (
              <strong>Herdr / 新会话</strong>
            )}
          </div>

          {active && (
            <div className="herdr-stage-tools">
              <button
                type="button"
                className={`herdr-pill-btn${rawOpen ? " is-active" : ""}`}
                onClick={() => setRawOpen((v) => !v)}
              >
                {rawOpen ? "收起原始终端" : "原始终端"}
              </button>
            </div>
          )}
        </header>

        {actionErr && (
          <div className="herdr-stage-alert" role="alert">
            {actionErr}
          </div>
        )}

        {!active ? (
          <div className="herdr-hero-stage">
            <HerdrComposer
              mode="hero"
              api={api}
              fleet={fleet}
              selection={selection}
              onChangeSelection={setSelection}
              onOpenProjectPicker={(m) => setNewProjectMachine(m)}
              activeMachineId={selection.machineId}
              busy={busySend}
              onSend={handleSend}
            />
          </div>
        ) : (
          <>
            <HerdrChatView
              api={api}
              machineId={active.machineId}
              items={items}
              approval={approval}
              status={paneStatus}
              fallbackText={fallbackText}
              rawScreenOpen={rawOpen}
              rawScreenText={rawText}
              approvalBusy={busyAnswer}
              onAnswer={handleAnswer}
            />
            <HerdrComposer
              mode="docked"
              api={api}
              fleet={fleet}
              selection={selection}
              onChangeSelection={setSelection}
              onOpenProjectPicker={(m) => setNewProjectMachine(m)}
              activeMachineId={active.machineId}
              sessionStatus={paneStatus}
              busy={busySend}
              onSend={handleSend}
              onInterrupt={() => void api.sendKeys(active.machineId, active.paneId, ["ctrl+c"])}
            />
          </>
        )}
      </main>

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

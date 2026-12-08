/** Herdr 侧栏：顶部 3×5 自定义卡 + 1×1 空间格阵 + 机器/项目/Agent 树 + 统一底栏。 */
import { useEffect, useMemo, useRef, useState, useSyncExternalStore } from "react";
import type {
  FleetSnapshot,
  HerdrMachineMeta,
  HerdrProjectMeta,
  HerdrSessionMeta,
  RailActionLike,
  SpaceRect,
  SpacesControl,
  SpacesSnapshot,
} from "./types";

export const HERDR_ICON_SVG =
  '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="3" y="4" width="18" height="16" rx="2.5"/><path d="M8 9h8"/><path d="M8 13h5"/><circle cx="16.5" cy="14.5" r="1.2" fill="currentColor" stroke="none"/></svg>';

const EMPTY_SPACES: SpacesSnapshot = { activeId: "", items: [] };

function toRect(el: HTMLElement | null): SpaceRect | undefined {
  if (!el) return undefined;
  const r = el.getBoundingClientRect();
  return r.width > 0 && r.height > 0 ? { left: r.left, top: r.top, width: r.width, height: r.height } : undefined;
}

function StatusGlyph({ status }: { status: string }) {
  const ref = useRef<HTMLSpanElement>(null);
  useEffect(() => {
    const el = ref.current;
    if (!el || status !== "working" || window.matchMedia("(prefers-reduced-motion: reduce)").matches) return;
    const anim = el.animate([{ transform: "rotate(0deg)" }, { transform: "rotate(360deg)" }], {
      duration: 950,
      iterations: Infinity,
      easing: "linear",
    });
    return () => anim.cancel();
  }, [status]);

  if (status === "working") {
    return (
      <span ref={ref} className="herdr-status-spin" aria-label="运行中">
        <svg viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.8" aria-hidden="true">
          <path d="M8 2.2a5.8 5.8 0 1 1-4.6 2.3" strokeLinecap="round" />
        </svg>
      </span>
    );
  }
  if (status === "blocked") {
    return <span className="herdr-status-dot is-blocked" aria-label="等待确认" />;
  }
  if (status === "done") {
    return <span className="herdr-status-dot is-done" aria-label="已完成" />;
  }
  return <span className="herdr-status-dot" aria-label="空闲" />;
}

export interface SidebarProps {
  fleet: FleetSnapshot | null;
  spaces?: SpacesControl;
  railActions: readonly RailActionLike[];
  selectedKey: string | null;
  onNewSession: (machineId?: string, project?: HerdrProjectMeta) => void;
  onSelectSession: (machine: HerdrMachineMeta, project: HerdrProjectMeta, session: HerdrSessionMeta) => void;
  onCloseSession: (machineId: string, paneId: string) => void;
  onOpenNewProject: (machine: HerdrMachineMeta) => void;
  onOpenMachines: () => void;
  onRefresh: () => void;
  mobileOpen: boolean;
  onCloseMobile: () => void;
}

export function HerdrSidebar(props: SidebarProps) {
  const {
    fleet,
    spaces,
    railActions,
    selectedKey,
    onNewSession,
    onSelectSession,
    onCloseSession,
    onOpenNewProject,
    onOpenMachines,
    onRefresh,
    mobileOpen,
    onCloseMobile,
  } = props;

  const heroRef = useRef<HTMLDivElement>(null);
  const asideRef = useRef<HTMLElement>(null);
  const [searchOpen, setSearchOpen] = useState(false);
  const [query, setQuery] = useState("");
  const [collapsed, setCollapsed] = useState<Record<string, boolean>>({});

  useEffect(() => {
    const el = asideRef.current;
    if (!el) return;
    const mq = window.matchMedia("(max-width: 760px)");
    const sync = () => {
      el.inert = mq.matches && !mobileOpen;
    };
    sync();
    mq.addEventListener("change", sync);
    return () => {
      mq.removeEventListener("change", sync);
      el.inert = false;
    };
  }, [mobileOpen]);

  const spaceSnap = useSyncExternalStore(
    (cb) => (spaces ? spaces.subscribe(cb) : () => {}),
    () => (spaces ? spaces.snapshot() : EMPTY_SPACES),
    () => EMPTY_SPACES,
  );
  const otherSpaces = useMemo(
    () => spaceSnap.items.filter((item) => item.id !== spaceSnap.activeId),
    [spaceSnap],
  );

  const summary = useMemo(() => {
    if (!fleet) return "连接中…";
    const online = fleet.machines.filter((m) => m.online).length;
    if (fleet.blocked_count > 0) return `${online} 台在线 · ${fleet.blocked_count} 待确认`;
    if (fleet.working_count > 0) return `${online} 台在线 · ${fleet.working_count} 运行中`;
    return `${online}/${fleet.machines.length} 台机器在线`;
  }, [fleet]);

  const lowerQuery = query.trim().toLowerCase();
  const machines = fleet?.machines ?? [];
  const primaryRail = railActions[0];

  const toggleProject = (key: string) => {
    setCollapsed((prev) => ({ ...prev, [key]: !prev[key] }));
  };

  return (
    <>
      {mobileOpen && <div className="herdr-drawer-scrim" onClick={onCloseMobile} aria-hidden="true" />}
      <aside ref={asideRef} className={`herdr-sidebar${mobileOpen ? " is-open" : ""}`} aria-label="Herdr 多机器会话">
        <div className="herdr-sidebar-top">
          <div ref={heroRef} className="herdr-hero-card">
            <span className="herdr-hero-mark" dangerouslySetInnerHTML={{ __html: HERDR_ICON_SVG }} />
            <span className="herdr-hero-copy">
              <strong className="herdr-hero-title">Herdr</strong>
              <span className="herdr-hero-sub">{summary}</span>
            </span>
            <button type="button" className="herdr-icon-btn" onClick={onRefresh} title="刷新拓扑" aria-label="刷新拓扑">
              <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" aria-hidden="true">
                <path d="M21 12a9 9 0 1 1-2.6-6.4L21 8" strokeLinecap="round" strokeLinejoin="round" />
                <path d="M21 3v5h-5" strokeLinecap="round" strokeLinejoin="round" />
              </svg>
            </button>
          </div>

          {otherSpaces.length > 0 && spaces && (
            <nav className="herdr-space-dock" aria-label="切换空间">
              {otherSpaces.map((item) => (
                <button
                  key={item.id}
                  type="button"
                  className="herdr-space-tile"
                  title={item.summary ? `${item.label} · ${item.summary}` : item.label}
                  aria-label={`切换到 ${item.label}`}
                  onClick={(ev) => {
                    onCloseMobile();
                    spaces.activate(item.id, {
                      heroRect: toRect(heroRef.current),
                      tileRect: toRect(ev.currentTarget),
                    });
                  }}
                >
                  <span className="herdr-space-tile-icon" aria-hidden="true" dangerouslySetInnerHTML={{ __html: item.iconSvg }} />
                  {(item.alert || item.live) && (
                    <span className={`herdr-space-tile-dot${item.alert ? " is-alert" : " is-live"}`} aria-hidden="true" />
                  )}
                </button>
              ))}
            </nav>
          )}

          <div className="herdr-actions-row">
            <button
              type="button"
              className="herdr-new-btn"
              onClick={() => {
                onNewSession();
                onCloseMobile();
              }}
            >
              <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" aria-hidden="true">
                <path d="M12 20h9" strokeLinecap="round" />
                <path d="M16.5 3.5a2.1 2.1 0 0 1 3 3L7 19l-4 1 1-4Z" strokeLinejoin="round" />
              </svg>
              <span>新会话</span>
            </button>
            <button
              type="button"
              className={`herdr-icon-btn${searchOpen ? " is-active" : ""}`}
              onClick={() => {
                setSearchOpen((v) => !v);
                if (searchOpen) setQuery("");
              }}
              aria-label="搜索会话"
              title="搜索会话"
            >
              <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" aria-hidden="true">
                <circle cx="11" cy="11" r="7" />
                <path d="m20 20-3.5-3.5" strokeLinecap="round" />
              </svg>
            </button>
          </div>

          {searchOpen && (
            <input
              className="herdr-search-input"
              type="search"
              placeholder="筛项目、分支或 Agent…"
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              autoFocus
            />
          )}
        </div>

        <div className="herdr-tree-scroll">
          {machines.map((machine) => (
            <section key={machine.id} className="herdr-machine-group">
              <div className="herdr-machine-head">
                <span className={`herdr-machine-dot${machine.online ? " is-online" : ""}`} aria-hidden="true" />
                <span className="herdr-machine-label" title={machine.ssh_target || "local"}>
                  {machine.label}
                </span>
                {machine.transport === "ssh" && <span className="herdr-machine-tag">SSH</span>}
                <button
                  type="button"
                  className="herdr-mini-plus"
                  onClick={() => onOpenNewProject(machine)}
                  title={`在 ${machine.label} 新建项目`}
                  aria-label={`在 ${machine.label} 新建项目`}
                >
                  +
                </button>
              </div>

              {!machine.online && (
                <p className="herdr-machine-hint">{machine.error || "离线或 Herdr 未启动"}</p>
              )}

              {machine.projects.map((proj) => {
                const projKey = `${machine.id}:${proj.workspace_id}`;
                const projMatches =
                  !lowerQuery ||
                  proj.label.toLowerCase().includes(lowerQuery) ||
                  (proj.branch || "").toLowerCase().includes(lowerQuery);
                const filteredSessions = lowerQuery && !projMatches
                  ? proj.sessions.filter(
                      (s) =>
                        s.title.toLowerCase().includes(lowerQuery) ||
                        s.agent.toLowerCase().includes(lowerQuery),
                    )
                  : proj.sessions;
                if (lowerQuery && !projMatches && filteredSessions.length === 0) {
                  return null;
                }
                const isCollapsed = !!collapsed[projKey];
                return (
                  <div key={projKey} className="herdr-project-block">
                    <div className="herdr-project-row">
                      <button type="button" className="herdr-project-btn" onClick={() => toggleProject(projKey)}>
                        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7" aria-hidden="true">
                          <path d="M3 7.5A2.5 2.5 0 0 1 5.5 5H10l2 2h6.5A2.5 2.5 0 0 1 21 9.5v8a2.5 2.5 0 0 1-2.5 2.5h-13A2.5 2.5 0 0 1 3 17.5Z" />
                        </svg>
                        <span className="herdr-project-name">{proj.label}</span>
                        {proj.branch && <span className="herdr-project-branch">{proj.branch}</span>}
                      </button>
                      <button
                        type="button"
                        className="herdr-mini-plus herdr-project-add"
                        onClick={() => {
                          onNewSession(machine.id, proj);
                          onCloseMobile();
                        }}
                        title={`在 ${proj.label} 新建会话`}
                        aria-label={`在 ${proj.label} 新建会话`}
                      >
                        +
                      </button>
                    </div>

                    {!isCollapsed && filteredSessions.length > 0 && (
                      <ul className="herdr-session-list">
                        {filteredSessions.map((sess) => {
                          const sKey = `${machine.id}/${sess.pane_id}`;
                          const active = selectedKey === sKey;
                          return (
                            <li key={sKey} className={`herdr-session-item${active ? " is-active" : ""}`}>
                              <button
                                type="button"
                                className="herdr-session-btn"
                                onClick={() => {
                                  onSelectSession(machine, proj, sess);
                                  onCloseMobile();
                                }}
                              >
                                <StatusGlyph status={sess.agent_status} />
                                <span className="herdr-session-title">{sess.title || sess.agent || "会话"}</span>
                                {sess.agent && <span className="herdr-session-agent">{sess.agent}</span>}
                              </button>
                              <button
                                type="button"
                                className="herdr-session-close"
                                title="关闭窗格"
                                aria-label={`关闭 ${sess.title || sess.pane_id}`}
                                onClick={(e) => {
                                  e.stopPropagation();
                                  onCloseSession(machine.id, sess.pane_id);
                                }}
                              >
                                ×
                              </button>
                            </li>
                          );
                        })}
                      </ul>
                    )}
                  </div>
                );
              })}
            </section>
          ))}

          <button type="button" className="herdr-add-machine-btn" onClick={onOpenMachines}>
            + 管理本机与远端机器
          </button>
        </div>

        <footer className="herdr-sidebar-footer">
          {primaryRail ? (
            <button type="button" className="herdr-footer-btn" onClick={() => primaryRail.onActivate()}>
              <span className="herdr-footer-icon" aria-hidden="true" dangerouslySetInnerHTML={{ __html: primaryRail.iconSvg }} />
              <span>{primaryRail.label}</span>
            </button>
          ) : (
            <span className="herdr-footer-note">Herdr Space</span>
          )}
        </footer>
      </aside>
    </>
  );
}

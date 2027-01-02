/** Herdr 侧栏：通过插件目录组合 侧栏原语（品牌卡、空间格阵、搜索行、24px 渐隐滚动面、FLIP 项目树展开、NavigationRowMenu 防误触行菜单、MarqueeText 跑马灯、呼吸状态点阵与底栏），内置待确认置顶、双视角、全文搜索、PR 徽标、行内重命名与归档抽屉。 */
import { memo, useCallback, useEffect, useMemo, useRef, useState, useSyncExternalStore, type PointerEvent as ReactPointerEvent } from "react";
import { createPortal } from "react-dom";
import { useSpaceFactories } from "./factories";
import type { NavigationRowAction } from "@akashic/space-ui-v1";
import type {
  ArchivedSessionItem,
  FleetSnapshot,
  HerdrMachineMeta,
  HerdrProjectMeta,
  HerdrSessionMeta,
  PrInfo,
  RailActionLike,
  SearchHit,
  SpacesControl,
  SpacesSnapshot,
} from "./types";
import { HarnessGlyph, runnerDisplayName } from "./composer";

// Ram silhouette from herdrdev/herdr-app (Apache-2.0); see THIRD_PARTY_NOTICES.md.
// Monochrome currentColor mark matches Akashic's own Paper & Ink monochrome brand silhouette.
export const HERDR_ICON_SVG =
  '<svg viewBox="0 0 1024 1024" aria-hidden="true"><path d="M2794 3710 c-129 -33 -299 -135 -359 -214 -21 -28 -26 -42 -21 -63 9 -38 154 -178 199 -192 32 -11 41 -9 104 23 171 86 354 70 475 -43 150 -138 150 -379 0 -511 -107 -95 -278 -94 -386 2 l-46 40 -11 -29 c-16 -40 -14 -122 4 -164 60 -144 264 -222 452 -174 360 92 559 494 430 868 -36 103 -81 173 -175 267 -71 72 -100 93 -180 132 -52 26 -127 54 -167 62 -96 21 -230 20 -319 -4z M2183 3695 c-116 -32 -221 -108 -273 -199 -17 -28 -30 -54 -30 -58 0 -4 20 1 45 12 66 28 220 68 294 76 64 7 65 7 137 83 40 41 71 77 69 79 -2 2 -21 8 -42 13 -55 12 -140 10 -200 -6z M2212 3388 c-159 -22 -390 -122 -559 -241 -299 -210 -585 -600 -609 -828 -12 -118 40 -251 125 -318 96 -76 178 -98 426 -116 110 -8 224 -21 254 -29 125 -34 230 -115 272 -211 11 -24 24 -81 30 -127 20 -170 65 -271 166 -374 34 -35 63 -65 63 -67 0 -1 -10 -27 -22 -57 -29 -76 -37 -259 -14 -350 42 -170 158 -318 311 -397 44 -23 98 -46 120 -52 22 -6 45 -14 51 -18 5 -5 15 -48 22 -96 6 -48 14 -92 17 -97 4 -6 415 -10 1131 -10 l1124 0 0 1584 0 1585 -55 -19 c-84 -29 -143 -68 -232 -154 l-83 -78 -54 49 c-111 102 -233 151 -391 160 -113 6 -199 -10 -298 -54 l-60 -27 -26 34 c-37 51 -120 134 -127 128 -3 -4 0 -34 7 -67 17 -89 7 -268 -21 -356 -103 -328 -377 -545 -688 -545 -161 0 -273 41 -373 137 -37 35 -66 75 -85 116 -79 173 -8 407 124 407 44 0 68 -14 117 -66 74 -78 167 -82 238 -9 60 62 72 147 33 231 -42 90 -120 130 -238 122 -50 -4 -85 -14 -131 -37 -89 -45 -122 -52 -176 -40 -92 20 -262 163 -302 253 -11 25 -21 45 -22 45 -1 -1 -30 -6 -65 -11z m-256 -505 c115 -88 129 -102 132 -131 2 -18 -2 -40 -9 -49 -7 -8 -69 -55 -138 -105 -103 -73 -130 -88 -151 -83 -35 8 -51 34 -48 74 3 31 12 42 83 92 44 31 80 61 82 66 1 4 -30 31 -69 58 -39 28 -77 56 -85 63 -18 19 -16 72 4 94 32 35 63 23 199 -79z m528 -88 c23 -24 28 -52 14 -82 l-13 -28 -141 -3 c-130 -2 -142 -1 -158 17 -23 26 -24 66 -1 91 16 18 32 20 151 20 105 0 136 -3 148 -15z" transform="translate(-80 967) scale(.22 -.22)" fill="currentColor" /></svg>';

const EMPTY_SPACES: SpacesSnapshot = { activeId: "", items: [] };
const VIEW_MODE_KEY = "akashic.herdr.sidebar-view";
/** 与 Akashic GroupNavigationRow 同一口径：项目超过 6 条会话时默认铺前 5 条，其余收进「展开更多」。 */
const GROUP_SESSION_LIMIT = 5;

function readViewMode(): "tree" | "recent" {
  try {
    return localStorage.getItem(VIEW_MODE_KEY) === "recent" ? "recent" : "tree";
  } catch {
    return "tree";
  }
}

function FolderGlyph({ open }: { open: boolean }) {
  if (open) {
    return (
      <svg className="herdr-folder-icon" width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.75" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
        <path d="m6 14 1.5-2.9A2 2 0 0 1 9.24 10H20a2 2 0 0 1 1.94 2.5l-1.54 6a2 2 0 0 1-1.95 1.5H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h3.9a2 2 0 0 1 1.69.9l.81 1.2a2 2 0 0 0 1.67.9H18a2 2 0 0 1 2 2v2" />
      </svg>
    );
  }
  return (
    <svg className="herdr-folder-icon" width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.75" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <path d="M20 20a2 2 0 0 0 2-2V8a2 2 0 0 0-2-2h-7.9a2 2 0 0 1-1.69-.9L9.6 3.9A2 2 0 0 0 7.93 3H4a2 2 0 0 0-2 2v13a2 2 0 0 0 2 2Z" />
    </svg>
  );
}

function PlusGlyph() {
  return (
    <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" aria-hidden="true">
      <path d="M12 5v14M5 12h14" />
    </svg>
  );
}

function MenuActionIcon({ kind }: { kind: "new" | "pin" | "rename" | "restart" | "mute" | "peek" | "archive" | "close" | "refresh" }) {
  if (kind === "new") {
    return (
      <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" aria-hidden="true">
        <path d="M12 5v14M5 12h14" />
      </svg>
    );
  }
  if (kind === "pin") {
    return (
      <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
        <path d="M12 17v5M9 10.76a2 2 0 0 1-1.11 1.79l-1.78.9A2 2 0 0 0 5 15.24V16a1 1 0 0 0 1 1h12a1 1 0 0 0 1-1v-.76a2 2 0 0 0-1.11-1.79l-1.78-.9A2 2 0 0 1 15 10.76V7a1 1 0 0 1 1-1 2 2 0 0 0 0-4H8a2 2 0 0 0 0 4 1 1 0 0 1 1 1z" />
      </svg>
    );
  }
  if (kind === "rename") {
    return (
      <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
        <path d="M12 20h9M16.5 3.5a2.1 2.1 0 0 1 3 3L7 19l-4 1 1-4Z" />
      </svg>
    );
  }
  if (kind === "restart" || kind === "refresh") {
    return (
      <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
        <path d="M21 12a9 9 0 1 1-2.6-6.4L21 8" />
        <path d="M21 3v5h-5" />
      </svg>
    );
  }
  if (kind === "mute") {
    return (
      <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
        <path d="M8.7 3A6 6 0 0 1 18 8a21.3 21.3 0 0 0 .6 5" />
        <path d="M17 17H3s3-2 3-9a4.67 4.67 0 0 1 .3-1.7" />
        <path d="M10.3 21a1.94 1.94 0 0 0 3.4 0" />
        <path d="m2 2 20 20" />
      </svg>
    );
  }
  if (kind === "peek") {
    return (
      <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
        <polyline points="4 17 10 11 4 5" />
        <line x1="12" x2="20" y1="19" y2="19" />
      </svg>
    );
  }
  if (kind === "archive") {
    return (
      <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
        <rect width="20" height="5" x="2" y="3" rx="1" />
        <path d="M4 8v11a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8" />
        <path d="M10 12h4" />
      </svg>
    );
  }
  return (
    <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <path d="M3 6h18M19 6v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6M8 6V4a2 2 0 0 1 2-2h4a2 2 0 0 1 2 2v2" />
    </svg>
  );
}

function ServerGlyph() {
  return (
    <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.75" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <rect width="20" height="8" x="2" y="2" rx="2" ry="2" />
      <rect width="20" height="8" x="2" y="14" rx="2" ry="2" />
      <line x1="6" x2="6.01" y1="6" y2="6" />
      <line x1="6" x2="6.01" y1="18" y2="18" />
    </svg>
  );
}

/** 复用 Core SessionStatusMark：空闲完全静默，运行中是 Core 原生 3×3 呼吸旋涡，等待确认用警示点。 */
function SessionStatusTail({ status }: { status: string }) {
  const { SessionStatusMark } = useSpaceFactories();

  if (status === "working") {
    return <SessionStatusMark status="running" />;
  }
  if (status === "blocked") {
    return <span className="herdr-session-alert-dot" role="status" aria-label="等待确认" />;
  }
  return null;
}

function HighlightSnippet({ text, needle }: { text: string; needle: string }) {
  const q = needle.trim();
  if (!q) return <>{text}</>;
  const idx = text.toLowerCase().indexOf(q.toLowerCase());
  if (idx < 0) return <>{text}</>;
  return (
    <>
      {text.slice(0, idx)}
      <mark className="herdr-search-mark">{text.slice(idx, idx + q.length)}</mark>
      {text.slice(idx + q.length)}
    </>
  );
}

interface FlatSessionEntry {
  machine: HerdrMachineMeta;
  project: HerdrProjectMeta;
  session: HerdrSessionMeta;
}

interface ProjectHoverCardState {
  anchor: DOMRect;
  portalTarget: Element;
  machine: HerdrMachineMeta;
  project: HerdrProjectMeta;
  activeCount: number;
}

export interface SidebarProps {
  inDrawer: boolean;
  fleet: FleetSnapshot | null;
  spaces?: SpacesControl;
  railActions: readonly RailActionLike[];
  selectedKey: string | null;
  prMap?: Record<string, readonly PrInfo[]>;
  archivedItems?: readonly ArchivedSessionItem[];
  onLoadArchived?: () => void;
  onSearchRemote?: (query: string) => Promise<readonly SearchHit[]>;
  onNewSession: (machineId?: string, project?: HerdrProjectMeta) => void;
  onSelectSession: (machine: HerdrMachineMeta, project: HerdrProjectMeta, session: HerdrSessionMeta) => void;
  onCloseSession: (machineId: string, paneId: string) => void;
  onPinSession?: (machineId: string, paneId: string, pinned: boolean) => void;
  onMuteSession?: (machineId: string, paneId: string, muted: boolean) => void;
  onRenameSession?: (machineId: string, paneId: string, title: string) => void;
  onArchiveSession?: (machineId: string, paneId: string, archived: boolean) => void;
  onRestartSession?: (machineId: string, paneId: string) => void;
  onPeekScreen: (machine: HerdrMachineMeta, project: HerdrProjectMeta, session: HerdrSessionMeta) => void;
  onOpenNewProject: (machine: HerdrMachineMeta) => void;
  onOpenMachines: () => void;
  onRefresh: () => void;
  onCloseDrawer: () => void;
  /** 抽屉模式弹窗排队（先撤抽屉再开二级框，对齐 CompactNavigation.afterClose）。 */
  onAfterCloseDrawer?: (action: () => void) => void;
}

export const HerdrSidebar = memo(function HerdrSidebar(props: SidebarProps) {
  const { MarqueeText, NavigationRowMenu, SidebarBrandCard, SidebarDisclosure, SidebarFooter, SidebarScrollArea, SidebarSearchBar, SidebarSpaceDock, SidebarToolbar } = useSpaceFactories();

  const {
    fleet,
    spaces,
    railActions,
    selectedKey,
    prMap,
    archivedItems = [],
    onLoadArchived,
    onSearchRemote,
    onNewSession,
    onSelectSession,
    onCloseSession,
    onPinSession,
    onMuteSession,
    onRenameSession,
    onArchiveSession,
    onRestartSession,
    onPeekScreen,
    onOpenNewProject,
    onOpenMachines,
    onRefresh,
    onCloseDrawer,
    onAfterCloseDrawer,
  } = props;
  const runAfterClose = onAfterCloseDrawer ?? ((fn: () => void) => { onCloseDrawer(); fn(); });

  const heroRef = useRef<HTMLDivElement>(null);
  const searchInputRef = useRef<HTMLInputElement>(null);
  const searchTriggerRef = useRef<HTMLButtonElement>(null);
  const [searchOpen, setSearchOpen] = useState(false);
  const [query, setQuery] = useState("");
  const [remoteHits, setRemoteHits] = useState<readonly SearchHit[]>([]);
  const [searchingRemote, setSearchingRemote] = useState(false);
  const [viewMode, setViewMode] = useState<"tree" | "recent">(readViewMode);
  const [collapsed, setCollapsed] = useState<Record<string, boolean>>({});
  const [expandedAllProjects, setExpandedAllProjects] = useState<Record<string, boolean>>({});
  const [armedCloseKey, setArmedCloseKey] = useState<string | null>(null);
  const [renamingKey, setRenamingKey] = useState<string | null>(null);
  const [renameDraft, setRenameDraft] = useState("");
  const [archiveOpen, setArchiveOpen] = useState(false);
  const [hoverCard, setHoverCard] = useState<ProjectHoverCardState | null>(null);
  const confirmTimerRef = useRef(0);
  const hoverTimerRef = useRef(0);
  const rowMenuOpenRef = useRef(false);

  const disarmClose = useCallback(() => {
    window.clearTimeout(confirmTimerRef.current);
    confirmTimerRef.current = 0;
    setArmedCloseKey(null);
  }, []);

  const clearHoverCard = useCallback(() => {
    window.clearTimeout(hoverTimerRef.current);
    hoverTimerRef.current = 0;
    setHoverCard(null);
  }, []);

  const scheduleHoverCard = useCallback(
    (
      ev: ReactPointerEvent<HTMLButtonElement>,
      machine: HerdrMachineMeta,
      project: HerdrProjectMeta,
      activeCount: number,
    ) => {
      if (ev.pointerType && ev.pointerType !== "mouse") return;
      if (!window.matchMedia("(hover: hover) and (pointer: fine)").matches) return;
      const btn = ev.currentTarget;
      window.clearTimeout(hoverTimerRef.current);
      hoverTimerRef.current = window.setTimeout(() => {
        hoverTimerRef.current = 0;
        if (!btn.isConnected || rowMenuOpenRef.current) return;
        setHoverCard({
          anchor: btn.getBoundingClientRect(),
          portalTarget: btn.closest(".herdr-root") ?? document.body,
          machine,
          project,
          activeCount,
        });
      }, 240);
    },
    [],
  );

  useEffect(() => () => {
    window.clearTimeout(confirmTimerRef.current);
    window.clearTimeout(hoverTimerRef.current);
  }, []);

  useEffect(() => {
    if (!hoverCard) return;
    const hide = () => clearHoverCard();
    window.addEventListener("scroll", hide, true);
    window.addEventListener("resize", hide);
    window.addEventListener("keydown", hide);
    return () => {
      window.removeEventListener("scroll", hide, true);
      window.removeEventListener("resize", hide);
      window.removeEventListener("keydown", hide);
    };
  }, [hoverCard, clearHoverCard]);

  const switchViewMode = (mode: "tree" | "recent") => {
    setViewMode(mode);
    try {
      localStorage.setItem(VIEW_MODE_KEY, mode);
    } catch {
      // 忽略存储受限
    }
  };

  // ⌘K / Ctrl+K 打开行内搜索，与 Akashic 侧栏一致。
  useEffect(() => {
    const onKey = (ev: KeyboardEvent) => {
      if ((ev.metaKey || ev.ctrlKey) && ev.key.toLowerCase() === "k") {
        const el = heroRef.current;
        if (!el || el.getClientRects().length === 0) return;
        ev.preventDefault();
        setSearchOpen(true);
        window.requestAnimationFrame(() => searchInputRef.current?.focus());
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);

  // 防抖触发后端全文搜索（标题 + transcript 片段）。
  useEffect(() => {
    const clean = query.trim();
    if (!clean || !onSearchRemote) {
      setRemoteHits([]);
      setSearchingRemote(false);
      return;
    }
    let alive = true;
    setSearchingRemote(true);
    const timer = window.setTimeout(() => {
      void onSearchRemote(clean)
        .then((hits) => {
          if (alive) setRemoteHits(hits);
        })
        .catch(() => {
          if (alive) setRemoteHits([]);
        })
        .finally(() => {
          if (alive) setSearchingRemote(false);
        });
    }, 200);
    return () => {
      alive = false;
      window.clearTimeout(timer);
    };
  }, [query, onSearchRemote]);

  const subscribeSpaces = useCallback(
    (cb: () => void) => (spaces ? spaces.subscribe(cb) : () => {}),
    [spaces],
  );
  const getSpacesSnapshot = useCallback(
    () => (spaces ? spaces.snapshot() : EMPTY_SPACES),
    [spaces],
  );
  const getEmptySpaces = useCallback(() => EMPTY_SPACES, []);
  const spaceSnap = useSyncExternalStore(subscribeSpaces, getSpacesSnapshot, getEmptySpaces);

  // 顶部 3×5 品牌卡双行摘要：与 Akashic 54px 顶卡同高对齐，常态静默呈现在线概况，异常优先提醒。
  const brandSubtitle = useMemo(() => {
    if (!fleet) return "正在连接工作区…";
    if (fleet.blocked_count > 0) return `${fleet.blocked_count} 个会话等待确认`;
    const offline = fleet.machines.filter((m) => !m.online).length;
    if (offline > 0) return `${offline} 台机器离线`;
    if (fleet.working_count > 0) return `${fleet.working_count} 个会话运行中`;
    const totalSessions = fleet.machines.reduce(
      (sum, m) => sum + m.projects.reduce((ps, p) => ps + p.sessions.filter((s) => !s.archived).length, 0),
      0,
    );
    const onlineCount = fleet.machines.filter((m) => m.online).length;
    if (totalSessions === 0) return "点这里开始一段编码会话";
    return onlineCount > 1 ? `${onlineCount} 台机器 · ${totalSessions} 个会话` : `${totalSessions} 个活跃会话`;
  }, [fleet]);

  const lowerQuery = query.trim().toLowerCase();
  const searching = Boolean(lowerQuery);
  const machines = fleet?.machines ?? [];
  const primaryRail = railActions[0];

  // 抽屉首屏约 20 行。项目默认露出 5 个窗格，滚近末端再补一屏，搜索始终使用完整目录。
  const [pages, setPages] = useState(1);
  const tail = useRef<HTMLDivElement>(null);
  const limit = props.inDrawer ? pages * 20 : Infinity;
  const projectLimit = limit / GROUP_SESSION_LIMIT;

  const allEntries = useMemo<FlatSessionEntry[]>(() => {
    const out: FlatSessionEntry[] = [];
    for (const m of machines) {
      for (const p of m.projects) {
        for (const s of p.sessions) {
          if (!s.archived) out.push({ machine: m, project: p, session: s });
        }
      }
    }
    return out;
  }, [machines]);

  const entryByKey = useMemo(() => {
    const map = new Map<string, FlatSessionEntry>();
    for (const e of allEntries) map.set(`${e.machine.id}/${e.session.pane_id}`, e);
    return map;
  }, [allEntries]);

  const blockedEntries = useMemo(
    () => allEntries.filter((e) => e.session.agent_status === "blocked"),
    [allEntries],
  );
  const pinnedEntries = useMemo(
    () => allEntries.filter((e) => e.session.pinned && e.session.agent_status !== "blocked"),
    [allEntries],
  );
  const recentEntries = useMemo(
    () =>
      [...allEntries].sort((a, b) => {
        const aScore = (a.session.agent_status === "blocked" ? 2 : a.session.agent_status === "working" ? 1 : 0);
        const bScore = (b.session.agent_status === "blocked" ? 2 : b.session.agent_status === "working" ? 1 : 0);
        if (bScore !== aScore) return bScore - aScore;
        return (b.session.last_active_ms ?? 0) - (a.session.last_active_ms ?? 0);
      }),
    [allEntries],
  );

  const visibleEntries = useMemo(() => {
    if (!lowerQuery) return allEntries;
    return allEntries.filter(
      ({ project, session }) =>
        project.label.toLowerCase().includes(lowerQuery) ||
        (project.branch || "").toLowerCase().includes(lowerQuery) ||
        (session.title || "").toLowerCase().includes(lowerQuery) ||
        (session.agent || "").toLowerCase().includes(lowerQuery),
    );
  }, [allEntries, lowerQuery]);

  const more = !searching && (viewMode === "recent" ? recentEntries.length > limit
    : machines.some(m => m.projects.length > projectLimit));
  useEffect(() => {
    const marker = tail.current;
    // herdr-nav-inner 是 SidebarScrollArea 的直接子节点。
    const root = marker?.closest(".herdr-nav-inner")?.parentElement;
    if (!marker || !root) return;
    const observer = new IntersectionObserver(([entry]) => {
      if (entry.isIntersecting) setPages(pages + 1);
    }, { root, rootMargin: "0px 0px 80px" });
    observer.observe(marker);
    return () => observer.disconnect();
  }, [more, pages]);

  const closeSearch = (focusTrigger = false) => {
    setQuery("");
    setRemoteHits([]);
    setSearchOpen(false);
    if (focusTrigger) window.requestAnimationFrame(() => searchTriggerRef.current?.focus({ preventScroll: true }));
  };

  const toggleProject = (key: string) => {
    clearHoverCard();
    setCollapsed((prev) => ({ ...prev, [key]: !prev[key] }));
  };

  const commitRename = (machineId: string, paneId: string) => {
    const clean = renameDraft.trim();
    setRenamingKey(null);
    if (clean && onRenameSession) onRenameSession(machineId, paneId, clean);
  };

  const buildSessionActions = (
    machine: HerdrMachineMeta,
    proj: HerdrProjectMeta,
    sess: HerdrSessionMeta,
    sKey: string,
    displayTitle: string,
  ): NavigationRowAction[] => {
    const isArmed = armedCloseKey === sKey;
    const list: NavigationRowAction[] = [];
    if (onPinSession) {
      list.push({
        label: sess.pinned ? "取消置顶" : "置顶会话",
        icon: <MenuActionIcon kind="pin" />,
        onSelect: () => onPinSession(machine.id, sess.pane_id, !sess.pinned),
      });
    }
    if (onRenameSession) {
      list.push({
        label: "重命名",
        icon: <MenuActionIcon kind="rename" />,
        onSelect: () => {
          setRenameDraft(displayTitle);
          setRenamingKey(sKey);
        },
      });
    }
    if (onRestartSession) {
      list.push({
        label: "无损重启 (--resume)",
        icon: <MenuActionIcon kind="restart" />,
        onSelect: () => onRestartSession(machine.id, sess.pane_id),
      });
    }
    if (onMuteSession) {
      list.push({
        label: sess.muted ? "取消静音" : "静音通知",
        icon: <MenuActionIcon kind="mute" />,
        onSelect: () => onMuteSession(machine.id, sess.pane_id, !sess.muted),
      });
    }
    list.push({
      label: "查看原始终端",
      icon: <MenuActionIcon kind="peek" />,
      onSelect: () => {
        onPeekScreen(machine, proj, sess);
        onCloseDrawer();
      },
    });
    if (onArchiveSession) {
      list.push({
        label: "归档会话",
        icon: <MenuActionIcon kind="archive" />,
        onSelect: () => onArchiveSession(machine.id, sess.pane_id, true),
      });
    }
    // 删除/关闭走 Core 同一套两步防误触确认：首次选择保持菜单开启，3 秒或关菜单自动复位。
    list.push({
      label: isArmed ? "确认关闭会话" : "关闭会话",
      danger: true,
      icon: <MenuActionIcon kind="close" />,
      onSelect: (ev) => {
        if (!isArmed) {
          ev.preventDefault();
          window.clearTimeout(confirmTimerRef.current);
          setArmedCloseKey(sKey);
          confirmTimerRef.current = window.setTimeout(() => {
            confirmTimerRef.current = 0;
            setArmedCloseKey(null);
          }, 3000);
          return;
        }
        disarmClose();
        onCloseSession(machine.id, sess.pane_id);
      },
    });
    return list;
  };

  const renderSessionRow = (
    machine: HerdrMachineMeta,
    proj: HerdrProjectMeta,
    sess: HerdrSessionMeta,
    keyPrefix = "",
    showProjectSub = false,
  ) => {
    const sKey = `${machine.id}/${sess.pane_id}`;
    const active = selectedKey === sKey;
    const isRenaming = renamingKey === sKey;
    const rawTitle = (sess.title || "").trim();
    const isNumericPlaceholder = /^\d+$/.test(rawTitle);
    const displayTitle =
      rawTitle && rawTitle !== sess.agent && !(isNumericPlaceholder && sess.agent)
        ? rawTitle
        : sess.agent
          ? `${runnerDisplayName(sess.agent)} · 新会话`
          : "终端窗格";
    const tooltip = [
      displayTitle,
      sess.agent ? runnerDisplayName(sess.agent) : "",
      sess.model || "",
      proj.label,
    ]
      .filter(Boolean)
      .join(" · ");

    const actions = buildSessionActions(machine, proj, sess, sKey, displayTitle);

    return (
      <li key={`${keyPrefix}${sKey}`} className="herdr-session-item">
        <NavigationRowMenu
          title={displayTitle}
          actions={actions}
          className={`herdr-session-row${active ? " is-active" : ""}${sess.agent_status === "blocked" ? " is-blocked" : ""}`}
          onOpenChange={(open) => {
            rowMenuOpenRef.current = open;
            if (open) clearHoverCard();
            if (!open && armedCloseKey === sKey) disarmClose();
          }}
        >
          {isRenaming ? (
            <div className="herdr-session-rename" onClick={(e) => e.stopPropagation()}>
              <HarnessGlyph agent={sess.agent} />
              <input
                autoFocus
                value={renameDraft}
                aria-label="重命名会话"
                onChange={(e) => setRenameDraft(e.target.value)}
                onBlur={() => commitRename(machine.id, sess.pane_id)}
                onKeyDown={(e) => {
                  // 输入法组合态回车/Esc 属于选词，绝不误提交或退出重命名（兼容 Safari keyCode 229）。
                  if (e.nativeEvent.isComposing || e.nativeEvent.keyCode === 229) return;
                  if (e.key === "Enter") {
                    e.preventDefault();
                    commitRename(machine.id, sess.pane_id);
                  } else if (e.key === "Escape") {
                    e.preventDefault();
                    setRenamingKey(null);
                  }
                }}
              />
            </div>
          ) : (
            <button
              type="button"
              className="herdr-session-open"
              data-row-primary=""
              title={tooltip}
              onClick={() => {
                onSelectSession(machine, proj, sess);
                onCloseDrawer();
              }}
              onDoubleClick={(ev) => {
                if (!onRenameSession) return;
                ev.stopPropagation();
                setRenameDraft(displayTitle);
                setRenamingKey(sKey);
              }}
            >
              <HarnessGlyph agent={sess.agent} />
              <span className="herdr-session-copy">
                <span className="herdr-session-title">
                  <MarqueeText>{displayTitle}</MarqueeText>
                </span>
                {showProjectSub ? (
                  <span className="herdr-session-sub">
                    {proj.label}
                    {proj.branch ? ` · ${proj.branch}` : ""}
                  </span>
                ) : null}
              </span>
              {sess.muted ? <span className="herdr-session-muted" title="已静音">静</span> : null}
              {sess.agent_status === "working" || sess.agent_status === "blocked" ? (
                <span className="herdr-session-tail">
                  <SessionStatusTail status={sess.agent_status} />
                </span>
              ) : null}
            </button>
          )}
        </NavigationRowMenu>
      </li>
    );
  };

  const archivedCount = Math.max(fleet?.archived_count ?? 0, archivedItems.length);
  const hasOpenProject = useMemo(
    () => machines.some((m) => m.projects.some((p) => !collapsed[`${m.id}:${p.workspace_id}`])),
    [machines, collapsed],
  );

  return (
    <>
      <SidebarToolbar>
        <SidebarBrandCard
          heroRef={heroRef}
          iconSvg={HERDR_ICON_SVG}
          title="Herdr"
          subtitle={brandSubtitle}
          trailing={
            <button
              type="button"
              className="herdr-brand-refresh"
              onClick={onRefresh}
              title="刷新机器与会话"
              aria-label="刷新机器与会话"
            >
              <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" aria-hidden="true">
                <path d="M21 12a9 9 0 1 1-2.6-6.4L21 8" strokeLinecap="round" strokeLinejoin="round" />
                <path d="M21 3v5h-5" strokeLinecap="round" strokeLinejoin="round" />
              </svg>
            </button>
          }
        />

        {spaces ? (
          <SidebarSpaceDock
            activeId={spaceSnap.activeId}
            items={spaceSnap.items}
            heroRef={heroRef}
            onActivate={(id, geometry) => {
              onCloseDrawer();
              spaces.activate(id, geometry);
            }}
          />
        ) : null}

        <SidebarSearchBar
          open={searchOpen}
          query={query}
          placeholder="搜索会话标题与对话内容"
          newLabel="新会话"
          inputRef={searchInputRef}
          triggerRef={searchTriggerRef}
          onOpen={() => {
            setSearchOpen(true);
            window.requestAnimationFrame(() => searchInputRef.current?.focus());
          }}
          onClose={closeSearch}
          onChange={setQuery}
          onNew={() => {
            onNewSession();
            onCloseDrawer();
          }}
          onSubmitFirst={() => {
            if (visibleEntries.length === 0) return;
            const first = visibleEntries[0];
            onSelectSession(first.machine, first.project, first.session);
            closeSearch(false);
            onCloseDrawer();
          }}
        />

        {!searching ? (
          <div className="herdr-view-switch" role="tablist" aria-label="侧栏列表视角">
            <button
              type="button"
              role="tab"
              aria-selected={viewMode === "tree"}
              className={viewMode === "tree" ? "is-active" : ""}
              onClick={() => switchViewMode("tree")}
            >
              按项目
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={viewMode === "recent"}
              className={viewMode === "recent" ? "is-active" : ""}
              onClick={() => switchViewMode("recent")}
            >
              最近活跃
            </button>
          </div>
        ) : null}
      </SidebarToolbar>

      <SidebarScrollArea searching={searching} hasStickyGroup={searching || hasOpenProject}>
        <div className="herdr-nav-inner">
          {searching ? (
            <div className="herdr-search-results">
              {remoteHits.length > 0 ? (
                <section className="herdr-section" aria-label="全文搜索命中">
                  <header className="herdr-section-header">
                    <span className="herdr-section-title">全文匹配 ({remoteHits.length})</span>
                  </header>
                  <ul className="herdr-flat-sessions">
                    {remoteHits.map((hit) => {
                      const entry = entryByKey.get(`${hit.machine_id}/${hit.pane_id}`);
                      if (!entry) return null;
                      return (
                        <li key={`hit:${hit.machine_id}/${hit.pane_id}`} className="herdr-search-hit">
                          <button
                            type="button"
                            className="herdr-search-hit__btn"
                            onClick={() => {
                              onSelectSession(entry.machine, entry.project, entry.session);
                              closeSearch(false);
                              onCloseDrawer();
                            }}
                          >
                            <span className="herdr-search-hit__top">
                              <HarnessGlyph agent={hit.agent} />
                              <strong className="herdr-search-hit__title">
                                <HighlightSnippet text={hit.title} needle={query} />
                              </strong>
                              <span className="herdr-search-hit__proj">{hit.project_label}</span>
                            </span>
                            {hit.snippet ? (
                              <span className="herdr-search-hit__snippet">
                                <HighlightSnippet text={hit.snippet} needle={query} />
                              </span>
                            ) : null}
                          </button>
                        </li>
                      );
                    })}
                  </ul>
                </section>
              ) : visibleEntries.length > 0 ? (
                <section className="herdr-section" aria-label="匹配会话">
                  <ul className="herdr-flat-sessions">
                    {visibleEntries.map((e) => renderSessionRow(e.machine, e.project, e.session, "search:", true))}
                  </ul>
                </section>
              ) : (
                <p className="herdr-search-empty" role="status">
                  {searchingRemote ? "正在检索对话记录…" : "没有匹配的会话或对话片段"}
                </p>
              )}
            </div>
          ) : (
            <>
              {blockedEntries.length > 0 ? (
                <section className="herdr-section herdr-section--attention" aria-label="需要确认">
                  <header className="herdr-section-header">
                    <span className="herdr-section-title is-attention">需要确认 ({blockedEntries.length})</span>
                  </header>
                  <ul className="herdr-flat-sessions">
                    {blockedEntries.map((e) => renderSessionRow(e.machine, e.project, e.session, "attn:", true))}
                  </ul>
                </section>
              ) : null}

              {pinnedEntries.length > 0 ? (
                <section className="herdr-section" aria-label="置顶会话">
                  <header className="herdr-section-header">
                    <span className="herdr-section-title">置顶</span>
                  </header>
                  <ul className="herdr-flat-sessions">
                    {pinnedEntries.map((e) => renderSessionRow(e.machine, e.project, e.session, "pin:", true))}
                  </ul>
                </section>
              ) : null}

              {viewMode === "recent" ? (
                <section className="herdr-section" aria-label="最近活跃会话">
                  <header className="herdr-section-header">
                    <span className="herdr-section-title">最近活跃</span>
                  </header>
                  <ul className="herdr-flat-sessions">
                    {recentEntries.slice(0, limit).map((e) => renderSessionRow(e.machine, e.project, e.session, "rec:", true))}
                  </ul>
                </section>
              ) : (
                machines.map((machine) => (
                  <section key={machine.id} className="herdr-section" aria-label={machine.label}>
                    <header className="herdr-section-header">
                      <span className="herdr-section-title" title={machine.ssh_target || "local"}>
                        {machine.label}
                        {machine.transport === "ssh" ? <span className="herdr-section-sub"> · SSH</span> : null}
                        {!machine.online ? <span className="herdr-section-offline"> · 离线</span> : null}
                      </span>
                      <button
                        type="button"
                        className="herdr-section-icon"
                        onClick={() => runAfterClose(() => onOpenNewProject(machine))}
                        title={`在 ${machine.label} 新建项目`}
                        aria-label={`在 ${machine.label} 新建项目`}
                      >
                        <PlusGlyph />
                      </button>
                    </header>

                    {!machine.online ? (
                      <p className="herdr-machine-hint">{machine.error || "离线或 Herdr 未启动"}</p>
                    ) : null}

                    {machine.projects.slice(0, projectLimit).map((proj) => {
                      const projKey = `${machine.id}:${proj.workspace_id}`;
                      const activeSessions = proj.sessions.filter((s) => !s.archived);
                      const isOpen = !collapsed[projKey];
                      const prs = prMap?.[`${machine.id}:${proj.cwd}`] ?? [];
                      const topPr = prs[0];
                      // 与 Akashic GroupNavigationRow 同一口径：超过 6 条默认截断为 5 条，若当前活跃会话在截断外则自动顶入第 5 位。
                      const truncated = !searching && activeSessions.length > GROUP_SESSION_LIMIT + 1;
                      const showAll = Boolean(expandedAllProjects[projKey]);
                      const shownSessions = (() => {
                        if (!truncated || showAll) return activeSessions;
                        const head = activeSessions.slice(0, GROUP_SESSION_LIMIT);
                        const activeHit = activeSessions.find((s) => `${machine.id}/${s.pane_id}` === selectedKey);
                        if (activeHit && !head.includes(activeHit)) {
                          return [...head.slice(0, GROUP_SESSION_LIMIT - 1), activeHit];
                        }
                        return head;
                      })();
                      const hiddenCount = activeSessions.length - shownSessions.length;

                      const projectActions: NavigationRowAction[] = [
                        {
                          label: "新建会话",
                          icon: <MenuActionIcon kind="new" />,
                          onSelect: () => {
                            onNewSession(machine.id, proj);
                            onCloseDrawer();
                          },
                        },
                        {
                          label: "刷新状态",
                          icon: <MenuActionIcon kind="refresh" />,
                          onSelect: () => onRefresh(),
                        },
                      ];

                      return (
                        <SidebarDisclosure
                          key={projKey}
                          open={isOpen && activeSessions.length > 0}
                          instant={searching}
                          className="herdr-group"
                          header={
                            <NavigationRowMenu
                              title={proj.label}
                              actions={projectActions}
                              className={`herdr-group-row${isOpen ? " is-open" : ""}`}
                              onOpenChange={(open) => {
                                rowMenuOpenRef.current = open;
                                if (open) clearHoverCard();
                              }}
                            >
                              <button
                                type="button"
                                className="herdr-group-open"
                                data-row-primary=""
                                aria-expanded={isOpen}
                                onClick={() => toggleProject(projKey)}
                                onPointerEnter={(ev) => scheduleHoverCard(ev, machine, proj, activeSessions.length)}
                                onPointerLeave={clearHoverCard}
                              >
                                <FolderGlyph open={isOpen} />
                                <span className="herdr-group-name">{proj.label}</span>
                                {proj.branch ? <span className="herdr-group-branch">{proj.branch}</span> : null}
                                {topPr ? (
                                  <span
                                    className={`herdr-pr-badge${topPr.checks === "fail" ? " is-fail" : topPr.checks === "pass" ? " is-pass" : ""}`}
                                    title={`PR #${topPr.number}: ${topPr.title}`}
                                  >
                                    #{topPr.number}
                                    {topPr.checks === "pass" ? " ✓" : topPr.checks === "fail" ? " ✗" : ""}
                                  </span>
                                ) : null}
                              </button>
                              <button
                                type="button"
                                className="herdr-group-new"
                                tabIndex={-1}
                                onClick={() => {
                                  clearHoverCard();
                                  onNewSession(machine.id, proj);
                                  onCloseDrawer();
                                }}
                                title={`在 ${proj.label} 新建会话`}
                                aria-label={`在 ${proj.label} 新建会话`}
                              >
                                <PlusGlyph />
                              </button>
                            </NavigationRowMenu>
                          }
                        >
                          <ul className="herdr-group-sessions">
                            {shownSessions.map((sess) => renderSessionRow(machine, proj, sess, "tree:", false))}
                            {truncated ? (
                              <li className="herdr-group-more-item">
                                <button
                                  type="button"
                                  className="herdr-group-more-btn"
                                  onClick={() =>
                                    setExpandedAllProjects((prev) => ({ ...prev, [projKey]: !prev[projKey] }))
                                  }
                                >
                                  {showAll ? "收起部分会话" : `展开更多 (${hiddenCount})`}
                                </button>
                              </li>
                            ) : null}
                          </ul>
                        </SidebarDisclosure>
                      );
                    })}
                  </section>
                ))
              )}

              {more && <div ref={tail} aria-hidden="true" />}
              {archivedCount > 0 ? (
                <section className="herdr-archive-drawer" aria-label="已归档会话">
                  <button
                    type="button"
                    className="herdr-archive-toggle"
                    aria-expanded={archiveOpen}
                    onClick={() => {
                      const next = !archiveOpen;
                      setArchiveOpen(next);
                      if (next) onLoadArchived?.();
                    }}
                  >
                    <span>已归档会话 ({archivedCount})</span>
                    <span>{archiveOpen ? "收起" : "展开"}</span>
                  </button>
                  {archiveOpen ? (
                    <ul className="herdr-archive-list">
                      {archivedItems.map((item) => (
                        <li key={item.key} className="herdr-archive-row">
                          <HarnessGlyph agent={item.agent} />
                          <span className="herdr-archive-title" title={item.title}>{item.title || item.pane_id}</span>
                          {onArchiveSession ? (
                            <button
                              type="button"
                              className="herdr-archive-restore"
                              onClick={() => onArchiveSession(item.machine_id, item.pane_id, false)}
                            >
                              恢复
                            </button>
                          ) : null}
                        </li>
                      ))}
                    </ul>
                  ) : null}
                </section>
              ) : null}
            </>
          )}
        </div>
      </SidebarScrollArea>

      <SidebarFooter>
        <button
          type="button"
          className="herdr-sidebar__icon-action"
          onClick={() => runAfterClose(onOpenMachines)}
          title="管理机器"
          aria-label="管理机器"
        >
          <ServerGlyph />
        </button>
        {primaryRail ? (
          <button
            type="button"
            className="herdr-sidebar__action"
            onClick={() => runAfterClose(primaryRail.onActivate)}
          >
            <span className="herdr-sidebar__action-icon" aria-hidden="true" dangerouslySetInnerHTML={{ __html: primaryRail.iconSvg }} />
            <span>{primaryRail.label}</span>
          </button>
        ) : (
          <button
            type="button"
            className="herdr-sidebar__action"
            onClick={() => runAfterClose(onOpenMachines)}
          >
            <span>管理机器</span>
          </button>
        )}
      </SidebarFooter>

      {hoverCard
        ? createPortal(
            (() => {
              const cardWidth = 264;
              const gap = 10;
              const margin = 12;
              const fitsRight = hoverCard.anchor.right + gap + cardWidth + margin <= window.innerWidth;
              const left = fitsRight
                ? hoverCard.anchor.right + gap
                : Math.max(margin, Math.min(hoverCard.anchor.left, window.innerWidth - cardWidth - margin));
              const top = Math.max(margin, Math.min(hoverCard.anchor.top - 4, window.innerHeight - 160 - margin));
              return (
                <div className="herdr-group-hover-card" role="tooltip" style={{ left, top }}>
                  <div className="herdr-group-hover-card__head">
                    <FolderGlyph open />
                    <strong>{hoverCard.project.label}</strong>
                  </div>
                  <div className="herdr-group-hover-card__meta">
                    <span>{hoverCard.machine.label}</span>
                    {hoverCard.project.branch ? <span> · {hoverCard.project.branch}</span> : null}
                    <span> · {hoverCard.activeCount} 个活跃会话</span>
                  </div>
                  {hoverCard.project.cwd ? (
                    <code className="herdr-group-hover-card__path">{hoverCard.project.cwd}</code>
                  ) : null}
                  <div className="herdr-group-hover-card__foot">右键或点行尾菜单查看更多操作</div>
                </div>
              );
            })(),
            hoverCard.portalTarget,
          )
        : null}
    </>
  );
});

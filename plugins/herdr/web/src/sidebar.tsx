/** Herdr 侧栏：像素级对齐 Akashic DesktopSidebar 的拓扑、手感、轴线，内置待确认置顶、双视角、全文搜索、PR 徽标、行内重命名与归档抽屉。 */
import { memo, useCallback, useEffect, useMemo, useRef, useState, useSyncExternalStore } from "react";
import { createPortal } from "react-dom";
import type {
  ArchivedSessionItem,
  FleetSnapshot,
  HerdrMachineMeta,
  HerdrProjectMeta,
  HerdrSessionMeta,
  PrInfo,
  RailActionLike,
  SearchHit,
  SpaceRect,
  SpacesControl,
  SpacesSnapshot,
} from "./types";
import { HarnessGlyph, runnerDisplayName } from "./composer";

// Ram silhouette from herdrdev/herdr-app (Apache-2.0); see THIRD_PARTY_NOTICES.md.
// Monochrome currentColor mark matches Akashic's own Paper & Ink monochrome brand silhouette.
export const HERDR_ICON_SVG =
  '<svg viewBox="0 0 1024 1024" aria-hidden="true"><path d="M2794 3710 c-129 -33 -299 -135 -359 -214 -21 -28 -26 -42 -21 -63 9 -38 154 -178 199 -192 32 -11 41 -9 104 23 171 86 354 70 475 -43 150 -138 150 -379 0 -511 -107 -95 -278 -94 -386 2 l-46 40 -11 -29 c-16 -40 -14 -122 4 -164 60 -144 264 -222 452 -174 360 92 559 494 430 868 -36 103 -81 173 -175 267 -71 72 -100 93 -180 132 -52 26 -127 54 -167 62 -96 21 -230 20 -319 -4z M2183 3695 c-116 -32 -221 -108 -273 -199 -17 -28 -30 -54 -30 -58 0 -4 20 1 45 12 66 28 220 68 294 76 64 7 65 7 137 83 40 41 71 77 69 79 -2 2 -21 8 -42 13 -55 12 -140 10 -200 -6z M2212 3388 c-159 -22 -390 -122 -559 -241 -299 -210 -585 -600 -609 -828 -12 -118 40 -251 125 -318 96 -76 178 -98 426 -116 110 -8 224 -21 254 -29 125 -34 230 -115 272 -211 11 -24 24 -81 30 -127 20 -170 65 -271 166 -374 34 -35 63 -65 63 -67 0 -1 -10 -27 -22 -57 -29 -76 -37 -259 -14 -350 42 -170 158 -318 311 -397 44 -23 98 -46 120 -52 22 -6 45 -14 51 -18 5 -5 15 -48 22 -96 6 -48 14 -92 17 -97 4 -6 415 -10 1131 -10 l1124 0 0 1584 0 1585 -55 -19 c-84 -29 -143 -68 -232 -154 l-83 -78 -54 49 c-111 102 -233 151 -391 160 -113 6 -199 -10 -298 -54 l-60 -27 -26 34 c-37 51 -120 134 -127 128 -3 -4 0 -34 7 -67 17 -89 7 -268 -21 -356 -103 -328 -377 -545 -688 -545 -161 0 -273 41 -373 137 -37 35 -66 75 -85 116 -79 173 -8 407 124 407 44 0 68 -14 117 -66 74 -78 167 -82 238 -9 60 62 72 147 33 231 -42 90 -120 130 -238 122 -50 -4 -85 -14 -131 -37 -89 -45 -122 -52 -176 -40 -92 20 -262 163 -302 253 -11 25 -21 45 -22 45 -1 -1 -30 -6 -65 -11z m-256 -505 c115 -88 129 -102 132 -131 2 -18 -2 -40 -9 -49 -7 -8 -69 -55 -138 -105 -103 -73 -130 -88 -151 -83 -35 8 -51 34 -48 74 3 31 12 42 83 92 44 31 80 61 82 66 1 4 -30 31 -69 58 -39 28 -77 56 -85 63 -18 19 -16 72 4 94 32 35 63 23 199 -79z m528 -88 c23 -24 28 -52 14 -82 l-13 -28 -141 -3 c-130 -2 -142 -1 -158 17 -23 26 -24 66 -1 91 16 18 32 20 151 20 105 0 136 -3 148 -15z" transform="translate(-80 967) scale(.22 -.22)" fill="currentColor" /></svg>';

const EMPTY_SPACES: SpacesSnapshot = { activeId: "", items: [] };
const RAIL_WIDTH_KEY = "akashic.chat.rail-width";
const VIEW_MODE_KEY = "akashic.herdr.sidebar-view";
const RAIL_MIN_REM = 15;
const RAIL_MAX_REM = 26;

function toRect(el: HTMLElement | null): SpaceRect | undefined {
  if (!el) return undefined;
  const r = el.getBoundingClientRect();
  return r.width > 0 && r.height > 0 ? { left: r.left, top: r.top, width: r.width, height: r.height } : undefined;
}

function readViewMode(): "tree" | "recent" {
  try {
    return localStorage.getItem(VIEW_MODE_KEY) === "recent" ? "recent" : "tree";
  } catch {
    return "tree";
  }
}

/** Solar pen-new-square-linear — 与 Akashic 侧栏新会话完全一致的图标。 */
function NewChatGlyph() {
  return (
    <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <path d="M22 10.5V12C22 16.714 22 19.0711 20.5355 20.5355C19.0711 22 16.714 22 12 22C7.28595 22 4.92893 22 3.46447 20.5355C2 19.0711 2 16.714 2 12C2 7.28595 2 4.92893 3.46447 3.46447C4.92893 2 7.28595 2 12 2H13.5" />
      <path d="M17.3009 2.80624L16.652 3.45506L10.6872 9.41993C10.2832 9.82394 10.0812 10.0259 9.90743 10.2487C9.70249 10.5114 9.52679 10.7957 9.38344 11.0965C9.26191 11.3515 9.17157 11.6225 8.99089 12.1646L8.41242 13.9L8.03811 15.0229C7.9492 15.2897 8.01862 15.5837 8.21744 15.7826C8.41626 15.9814 8.71035 16.0508 8.97709 15.9619L10.1 15.5876L11.8354 15.0091C12.3775 14.8284 12.6485 14.7381 12.9035 14.6166C13.2043 14.4732 13.4886 14.2975 13.7513 14.0926C13.9741 13.9188 14.1761 13.7168 14.5801 13.3128L20.5449 7.34795L21.1938 6.69914C22.2687 5.62415 22.2687 3.88124 21.1938 2.80624C20.1188 1.73125 18.3759 1.73125 17.3009 2.80624Z" />
      <path d="M16.6522 3.45508C16.6522 3.45508 16.7333 4.83381 17.9499 6.05034C19.1664 7.26687 20.5451 7.34797 20.5451 7.34797M10.1002 15.5876L8.4126 13.9" />
    </svg>
  );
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

function EllipsisGlyph() {
  return (
    <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" aria-hidden="true">
      <circle cx="12" cy="12" r="1" />
      <circle cx="19" cy="12" r="1" />
      <circle cx="5" cy="12" r="1" />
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

/** 对齐 Akashic SessionStatusMark：空闲完全静默，运行中用 3×3 轻呼吸点阵，等待确认用警示点。 */
function SessionStatusTail({ status }: { status: string }) {
  if (status === "working") {
    return (
      <span className="herdr-session-swirl" role="status" aria-label="运行中">
        <span /><span /><span />
        <span /><span /><span />
        <span /><span /><span />
      </span>
    );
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

interface RowMenuState {
  x: number;
  y: number;
  kind: "session" | "project";
  machine: HerdrMachineMeta;
  project: HerdrProjectMeta;
  session?: HerdrSessionMeta;
}

export interface SidebarProps {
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
  mobileOpen: boolean;
  onCloseMobile: () => void;
}

export const HerdrSidebar = memo(function HerdrSidebar(props: SidebarProps) {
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
    mobileOpen,
    onCloseMobile,
  } = props;

  const heroRef = useRef<HTMLDivElement>(null);
  const asideRef = useRef<HTMLElement>(null);
  const searchInputRef = useRef<HTMLInputElement>(null);
  const searchTriggerRef = useRef<HTMLButtonElement>(null);
  const [searchOpen, setSearchOpen] = useState(false);
  const [query, setQuery] = useState("");
  const [remoteHits, setRemoteHits] = useState<readonly SearchHit[]>([]);
  const [searchingRemote, setSearchingRemote] = useState(false);
  const [viewMode, setViewMode] = useState<"tree" | "recent">(readViewMode);
  const [collapsed, setCollapsed] = useState<Record<string, boolean>>({});
  const [menu, setMenu] = useState<RowMenuState | null>(null);
  const [confirmClose, setConfirmClose] = useState(false);
  const [renamingKey, setRenamingKey] = useState<string | null>(null);
  const [renameDraft, setRenameDraft] = useState("");
  const [archiveOpen, setArchiveOpen] = useState(false);
  const confirmTimerRef = useRef(0);
  const menuPanelRef = useRef<HTMLDivElement>(null);

  const switchViewMode = (mode: "tree" | "recent") => {
    setViewMode(mode);
    try {
      localStorage.setItem(VIEW_MODE_KEY, mode);
    } catch {
      // 忽略存储受限
    }
  };

  const applyRailWidth = useCallback((rem: number | null) => {
    const root = asideRef.current?.parentElement;
    if (!root) return;
    root.style.gridTemplateColumns = rem === null ? "" : `${rem}rem minmax(0, 1fr)`;
  }, []);

  // 与 Akashic 侧栏共享 localStorage["akashic.chat.rail-width"]，但宽度直写到侧栏自身而非 documentElement 自定义属性：
  // 在根元素上写可继承 CSS 变量会导致拖拽每帧触发整页（含常驻主聊天）数万节点全量 Recalculate Style。
  useEffect(() => {
    document.documentElement.style.removeProperty("--ak-space-rail-width");
    const syncFromStorage = () => {
      try {
        const saved = localStorage.getItem(RAIL_WIDTH_KEY);
        if (!saved) {
          applyRailWidth(null);
          return;
        }
        const rem = Number.parseFloat(saved);
        if (Number.isFinite(rem) && rem >= RAIL_MIN_REM && rem <= RAIL_MAX_REM) {
          applyRailWidth(rem);
        }
      } catch {
        // 忽略存储读取受限
      }
    };
    syncFromStorage();
    const onStorage = (ev: StorageEvent) => {
      if (ev.key === RAIL_WIDTH_KEY || ev.key === null) syncFromStorage();
    };
    window.addEventListener("storage", onStorage);
    return () => window.removeEventListener("storage", onStorage);
  }, [applyRailWidth]);

  const handleResizePointerDown = useCallback(
    (ev: React.PointerEvent<HTMLDivElement>) => {
      if (!ev.isPrimary || ev.button !== 0) return;
      ev.preventDefault();
      const el = asideRef.current;
      if (!el) return;
      const target = ev.currentTarget;
      const pointerId = ev.pointerId;
      try {
        target.setPointerCapture(pointerId);
      } catch {
        // 合成事件无活动指针时忽略 capture
      }
      target.setAttribute("data-dragging", "true");
      const fontPx = Number.parseFloat(getComputedStyle(document.documentElement).fontSize) || 16;
      const minPx = RAIL_MIN_REM * fontPx;
      const maxPx = RAIL_MAX_REM * fontPx;
      const startX = ev.clientX;
      const startW = el.getBoundingClientRect().width;
      const initialRem = Math.round((startW / fontPx) * 20) / 20;
      let pendingRem: number | null = null;
      let appliedRem: number | null = initialRem;
      let rafId = 0;

      const flush = () => {
        rafId = 0;
        if (pendingRem === null || pendingRem === appliedRem) return;
        appliedRem = pendingRem;
        applyRailWidth(pendingRem);
      };

      const onMove = (mEv: PointerEvent) => {
        if (mEv.pointerId !== pointerId) return;
        const px = Math.min(maxPx, Math.max(minPx, startW + (mEv.clientX - startX)));
        const rem = Math.round((px / fontPx) * 20) / 20;
        if (rem === pendingRem) return;
        pendingRem = rem;
        if (!rafId) rafId = window.requestAnimationFrame(flush);
      };

      const onUp = (uEv: PointerEvent) => {
        if (uEv.pointerId !== pointerId) return;
        window.removeEventListener("pointermove", onMove);
        window.removeEventListener("pointerup", onUp);
        window.removeEventListener("pointercancel", onUp);
        if (rafId) {
          window.cancelAnimationFrame(rafId);
          rafId = 0;
        }
        target.removeAttribute("data-dragging");
        try {
          if (target.hasPointerCapture(pointerId)) target.releasePointerCapture(pointerId);
        } catch {
          // 忽略释放失败
        }
        if (pendingRem !== null && pendingRem !== appliedRem) {
          appliedRem = pendingRem;
          applyRailWidth(pendingRem);
        }
        if (pendingRem !== null && pendingRem !== initialRem) {
          try {
            localStorage.setItem(RAIL_WIDTH_KEY, String(pendingRem));
          } catch {
            // 忽略存储受限
          }
        }
      };

      window.addEventListener("pointermove", onMove);
      window.addEventListener("pointerup", onUp);
      window.addEventListener("pointercancel", onUp);
    },
    [applyRailWidth],
  );

  const handleResizeReset = useCallback(() => {
    applyRailWidth(null);
    try {
      localStorage.removeItem(RAIL_WIDTH_KEY);
    } catch {
      // 忽略
    }
  }, [applyRailWidth]);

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

  // ⌘K / Ctrl+K 打开行内搜索，与 Akashic 侧栏一致。
  useEffect(() => {
    const onKey = (ev: KeyboardEvent) => {
      if ((ev.metaKey || ev.ctrlKey) && ev.key.toLowerCase() === "k") {
        const el = asideRef.current;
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

  // 行菜单外部点击与 Esc 关闭，销毁时清理两步确认计时器。
  useEffect(() => {
    if (!menu) return;
    const close = () => {
      setMenu(null);
      setConfirmClose(false);
      window.clearTimeout(confirmTimerRef.current);
    };
    const onDown = (ev: MouseEvent) => {
      if (menuPanelRef.current?.contains(ev.target as Node)) return;
      close();
    };
    const onKey = (ev: KeyboardEvent) => {
      if (ev.key === "Escape") {
        ev.preventDefault();
        close();
      }
    };
    window.addEventListener("mousedown", onDown, true);
    window.addEventListener("keydown", onKey, true);
    return () => {
      window.removeEventListener("mousedown", onDown, true);
      window.removeEventListener("keydown", onKey, true);
    };
  }, [menu]);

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
  const otherSpaces = useMemo(
    () => spaceSnap.items.filter((item) => item.id !== spaceSnap.activeId),
    [spaceSnap],
  );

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

  const closeSearch = (focusTrigger: boolean) => {
    setQuery("");
    setRemoteHits([]);
    setSearchOpen(false);
    if (focusTrigger) window.requestAnimationFrame(() => searchTriggerRef.current?.focus({ preventScroll: true }));
  };

  const toggleProject = (key: string) => {
    setCollapsed((prev) => ({ ...prev, [key]: !prev[key] }));
  };

  const openMenuAt = (ev: React.MouseEvent<HTMLButtonElement>, next: Omit<RowMenuState, "x" | "y">) => {
    ev.stopPropagation();
    const rect = ev.currentTarget.getBoundingClientRect();
    window.clearTimeout(confirmTimerRef.current);
    setConfirmClose(false);
    setMenu({
      ...next,
      x: Math.min(window.innerWidth - 190, Math.max(12, rect.left)),
      y: Math.min(window.innerHeight - 240, rect.bottom + 4),
    });
  };

  const commitRename = (machineId: string, paneId: string) => {
    const clean = renameDraft.trim();
    setRenamingKey(null);
    if (clean && onRenameSession) onRenameSession(machineId, paneId, clean);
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

    return (
      <li
        key={`${keyPrefix}${sKey}`}
        className={`herdr-session-row${active ? " is-active" : ""}${sess.agent_status === "blocked" ? " is-blocked" : ""}`}
      >
        {isRenaming ? (
          <div className="herdr-session-rename">
            <HarnessGlyph agent={sess.agent} />
            <input
              autoFocus
              value={renameDraft}
              aria-label="重命名会话"
              onChange={(e) => setRenameDraft(e.target.value)}
              onBlur={() => commitRename(machine.id, sess.pane_id)}
              onKeyDown={(e) => {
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
            title={tooltip}
            onClick={() => {
              onSelectSession(machine, proj, sess);
              onCloseMobile();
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
              <span className="herdr-session-title">{displayTitle}</span>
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
        <button
          type="button"
          className="herdr-row-menu-btn"
          aria-label={`${displayTitle} 操作`}
          aria-haspopup="menu"
          onClick={(ev) => openMenuAt(ev, { kind: "session", machine, project: proj, session: sess })}
        >
          <EllipsisGlyph />
        </button>
      </li>
    );
  };

  const archivedCount = Math.max(fleet?.archived_count ?? 0, archivedItems.length);

  return (
    <>
      {mobileOpen && <div className="herdr-drawer-scrim" onClick={onCloseMobile} aria-hidden="true" />}
      <aside
        ref={asideRef}
        className={`herdr-sidebar${mobileOpen ? " is-open" : ""}`}
        data-space-region="sidebar"
        aria-label="Herdr 多机器会话"
      >
        <div className="herdr-sidebar__toolbar">
          <div ref={heroRef} className="herdr-brand-row" data-space-hero="">
            <span className="herdr-brand-main">
              <span className="herdr-brand-mark" aria-hidden="true" dangerouslySetInnerHTML={{ __html: HERDR_ICON_SVG }} />
              <span className="herdr-brand-copy">
                <strong className="herdr-brand-title">Herdr</strong>
                <span className="herdr-brand-sub" aria-hidden={!brandSubtitle || undefined}>{brandSubtitle || "\u00a0"}</span>
              </span>
            </span>
            <button type="button" className="herdr-brand-refresh" onClick={onRefresh} title="刷新机器与会话" aria-label="刷新机器与会话">
              <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" aria-hidden="true">
                <path d="M21 12a9 9 0 1 1-2.6-6.4L21 8" strokeLinecap="round" strokeLinejoin="round" />
                <path d="M21 3v5h-5" strokeLinecap="round" strokeLinejoin="round" />
              </svg>
            </button>
          </div>

          {otherSpaces.length > 0 && spaces && (
            <nav className="herdr-space-dock" aria-label="切换工作空间">
              {otherSpaces.map((item) => (
                <button
                  key={item.id}
                  type="button"
                  className="herdr-space-tile"
                  data-space-id={item.id}
                  title={item.summary ? `${item.label} · ${item.summary}` : item.label}
                  aria-label={`切换至 ${item.label}`}
                  onClick={(ev) => {
                    onCloseMobile();
                    spaces.activate(item.id, {
                      heroRect: toRect(heroRef.current),
                      tileRect: toRect(ev.currentTarget.querySelector(".herdr-space-tile-icon")),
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

          <div className="herdr-search-row">
            {searchOpen || searching ? (
              <label
                className="herdr-search-box"
                onBlur={(ev) => {
                  if (!query && !ev.currentTarget.contains(ev.relatedTarget as Node | null)) setSearchOpen(false);
                }}
              >
                <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" aria-hidden="true">
                  <circle cx="11" cy="11" r="7" />
                  <path d="m20 20-3.5-3.5" strokeLinecap="round" />
                </svg>
                <input
                  ref={searchInputRef}
                  type="text"
                  value={query}
                  placeholder="搜索会话标题与对话内容"
                  aria-label="搜索会话标题与对话内容"
                  autoFocus
                  onChange={(ev) => setQuery(ev.target.value)}
                  onKeyDown={(ev) => {
                    if (ev.nativeEvent.isComposing) return;
                    if (ev.key === "Escape") {
                      ev.preventDefault();
                      if (query) setQuery("");
                      else closeSearch(true);
                    } else if (ev.key === "Enter" && visibleEntries.length > 0) {
                      ev.preventDefault();
                      const first = visibleEntries[0];
                      onSelectSession(first.machine, first.project, first.session);
                      closeSearch(false);
                      onCloseMobile();
                    }
                  }}
                />
                <button
                  type="button"
                  className="herdr-search-clear"
                  aria-label={query ? "清除搜索" : "收起搜索"}
                  title={query ? "清除搜索" : "收起搜索"}
                  onMouseDown={(ev) => ev.preventDefault()}
                  onClick={() => {
                    if (query) {
                      setQuery("");
                      searchInputRef.current?.focus();
                    } else {
                      closeSearch(true);
                    }
                  }}
                >
                  <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" aria-hidden="true">
                    <path d="M18 6 6 18M6 6l12 12" />
                  </svg>
                </button>
              </label>
            ) : (
              <>
                <button
                  type="button"
                  className="herdr-new-row"
                  onClick={() => {
                    onNewSession();
                    onCloseMobile();
                  }}
                >
                  <NewChatGlyph />
                  <span>新会话</span>
                </button>
                <button
                  ref={searchTriggerRef}
                  type="button"
                  className="herdr-search-trigger"
                  aria-label="搜索会话"
                  title="搜索会话 (⌘K)"
                  onClick={() => {
                    setSearchOpen(true);
                    window.requestAnimationFrame(() => searchInputRef.current?.focus());
                  }}
                >
                  <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.75" aria-hidden="true">
                    <circle cx="11" cy="11" r="7" />
                    <path d="m20 20-3.5-3.5" strokeLinecap="round" />
                  </svg>
                </button>
              </>
            )}
          </div>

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
        </div>

        <div className="herdr-navigation">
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
                              onCloseMobile();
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
                    {recentEntries.map((e) => renderSessionRow(e.machine, e.project, e.session, "rec:", true))}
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
                        onClick={() => onOpenNewProject(machine)}
                        title={`在 ${machine.label} 新建项目`}
                        aria-label={`在 ${machine.label} 新建项目`}
                      >
                        <PlusGlyph />
                      </button>
                    </header>

                    {!machine.online ? (
                      <p className="herdr-machine-hint">{machine.error || "离线或 Herdr 未启动"}</p>
                    ) : null}

                    {machine.projects.map((proj) => {
                      const projKey = `${machine.id}:${proj.workspace_id}`;
                      const activeSessions = proj.sessions.filter((s) => !s.archived);
                      const isOpen = !collapsed[projKey];
                      const prs = prMap?.[`${machine.id}:${proj.cwd}`] ?? [];
                      const topPr = prs[0];

                      return (
                        <div key={projKey} className="herdr-group">
                          <div className={`herdr-group-row${isOpen ? " is-open" : ""}`}>
                            <button
                              type="button"
                              className="herdr-group-open"
                              aria-expanded={isOpen}
                              onClick={() => toggleProject(projKey)}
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
                              onClick={() => {
                                onNewSession(machine.id, proj);
                                onCloseMobile();
                              }}
                              title={`在 ${proj.label} 新建会话`}
                              aria-label={`在 ${proj.label} 新建会话`}
                            >
                              <PlusGlyph />
                            </button>
                            <button
                              type="button"
                              className="herdr-row-menu-btn"
                              aria-label={`${proj.label} 操作`}
                              aria-haspopup="menu"
                              onClick={(ev) => openMenuAt(ev, { kind: "project", machine, project: proj })}
                            >
                              <EllipsisGlyph />
                            </button>
                          </div>

                          {isOpen && activeSessions.length > 0 ? (
                            <ul className="herdr-group-sessions">
                              {activeSessions.map((sess) => renderSessionRow(machine, proj, sess, "tree:", false))}
                            </ul>
                          ) : null}
                        </div>
                      );
                    })}
                  </section>
                ))
              )}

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

        <footer className="herdr-sidebar__footer">
          <button
            type="button"
            className="herdr-sidebar__icon-action"
            onClick={onOpenMachines}
            title="管理机器"
            aria-label="管理机器"
          >
            <ServerGlyph />
          </button>
          {primaryRail ? (
            <button type="button" className="herdr-sidebar__action" onClick={() => primaryRail.onActivate()}>
              <span className="herdr-sidebar__action-icon" aria-hidden="true" dangerouslySetInnerHTML={{ __html: primaryRail.iconSvg }} />
              <span>{primaryRail.label}</span>
            </button>
          ) : (
            <button type="button" className="herdr-sidebar__action" onClick={onOpenMachines}>
              <span>管理机器</span>
            </button>
          )}
        </footer>

        <div
          className="herdr-sidebar__resizer"
          role="separator"
          aria-orientation="vertical"
          aria-label="调整侧栏宽度"
          onPointerDown={handleResizePointerDown}
          onDoubleClick={handleResizeReset}
        />
      </aside>

      {menu
        ? createPortal(
            <div
              ref={menuPanelRef}
              className="herdr-row-menu"
              role="menu"
              style={{ left: menu.x, top: menu.y }}
              onMouseDown={(ev) => ev.stopPropagation()}
            >
              {menu.kind === "project" ? (
                <>
                  <button
                    type="button"
                    role="menuitem"
                    className="herdr-row-menu__item"
                    onClick={() => {
                      onNewSession(menu.machine.id, menu.project);
                      setMenu(null);
                      onCloseMobile();
                    }}
                  >
                    新建会话
                  </button>
                  <button
                    type="button"
                    role="menuitem"
                    className="herdr-row-menu__item"
                    onClick={() => {
                      onRefresh();
                      setMenu(null);
                    }}
                  >
                    刷新状态
                  </button>
                </>
              ) : menu.session ? (
                <>
                  {onPinSession ? (
                    <button
                      type="button"
                      role="menuitem"
                      className="herdr-row-menu__item"
                      onClick={() => {
                        onPinSession(menu.machine.id, menu.session!.pane_id, !menu.session!.pinned);
                        setMenu(null);
                      }}
                    >
                      {menu.session.pinned ? "取消置顶" : "置顶会话"}
                    </button>
                  ) : null}
                  {onRenameSession ? (
                    <button
                      type="button"
                      role="menuitem"
                      className="herdr-row-menu__item"
                      onClick={() => {
                        const s = menu.session!;
                        const sKey = `${menu.machine.id}/${s.pane_id}`;
                        setRenameDraft(s.title && s.title !== s.agent ? s.title : runnerDisplayName(s.agent));
                        setRenamingKey(sKey);
                        setMenu(null);
                      }}
                    >
                      重命名
                    </button>
                  ) : null}
                  {onRestartSession ? (
                    <button
                      type="button"
                      role="menuitem"
                      className="herdr-row-menu__item"
                      onClick={() => {
                        onRestartSession(menu.machine.id, menu.session!.pane_id);
                        setMenu(null);
                      }}
                    >
                      无损重启 (--resume)
                    </button>
                  ) : null}
                  {onMuteSession ? (
                    <button
                      type="button"
                      role="menuitem"
                      className="herdr-row-menu__item"
                      onClick={() => {
                        onMuteSession(menu.machine.id, menu.session!.pane_id, !menu.session!.muted);
                        setMenu(null);
                      }}
                    >
                      {menu.session.muted ? "取消静音" : "静音通知"}
                    </button>
                  ) : null}
                  <button
                    type="button"
                    role="menuitem"
                    className="herdr-row-menu__item"
                    onClick={() => {
                      onPeekScreen(menu.machine, menu.project, menu.session!);
                      setMenu(null);
                      onCloseMobile();
                    }}
                  >
                    查看原始终端
                  </button>
                  {onArchiveSession ? (
                    <button
                      type="button"
                      role="menuitem"
                      className="herdr-row-menu__item"
                      onClick={() => {
                        onArchiveSession(menu.machine.id, menu.session!.pane_id, true);
                        setMenu(null);
                      }}
                    >
                      归档会话
                    </button>
                  ) : null}
                  <button
                    type="button"
                    role="menuitem"
                    className="herdr-row-menu__item is-danger"
                    onClick={() => {
                      if (!confirmClose) {
                        setConfirmClose(true);
                        window.clearTimeout(confirmTimerRef.current);
                        confirmTimerRef.current = window.setTimeout(() => setConfirmClose(false), 3000);
                        return;
                      }
                      const mId = menu.machine.id;
                      const pId = menu.session!.pane_id;
                      setMenu(null);
                      setConfirmClose(false);
                      onCloseSession(mId, pId);
                    }}
                  >
                    {confirmClose ? "确认关闭会话" : "关闭会话"}
                  </button>
                </>
              ) : null}
            </div>,
            asideRef.current?.closest(".herdr-root") ?? document.body,
          )
        : null}
    </>
  );
});

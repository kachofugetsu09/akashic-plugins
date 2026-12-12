/** Herdr 多机器右侧工作台：拓扑与顶栏逐像素对齐 Akashic conversation_ui，能力对齐 Alma artDock（跨本机/SSH 文件树与预览、Git 改动与 Diff、交互式 ANSI 多终端）。 */
import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type CSSProperties,
  type KeyboardEvent as ReactKeyboardEvent,
  type PointerEvent as ReactPointerEvent,
  type ReactNode,
  type RefObject,
} from "react";
import { useSpaceFactories } from "./factories";
import { currentTheme, subscribeTheme } from "@akashic/web-ui-v1";
import type { HerdrApi } from "./api";
import { parseAnsiLines } from "./ansi";
import { HerdrVisualFrame } from "./chat-view";
import type {
  GitChangedFile,
  GitDiffResponse,
  GitStatusResponse,
  HerdrMachineMeta,
  HerdrProjectMeta,
  HerdrSessionMeta,
  WorkspaceEntry,
  WorkspaceFileResponse,
  WorkspaceTreeResponse,
} from "./types";

export type CoreWorkbenchTabId = "files" | "git" | "terminal" | "design";
export type WorkbenchTabId = "launch" | CoreWorkbenchTabId | `terminal:${string}` | `file:${string}`;

const DESIGN_CHANNEL = "akashic.design.v1";
const DESIGN_FRAME_URL = "/design/assets/editor.html";
const DESIGN_RETRY_MS = 3000;

export function herdrDesignSessionId(machineId: string, paneId: string): string {
  const mid = (machineId || "local").trim() || "local";
  const pid = (paneId || "default").trim() || "default";
  return `herdr:${mid}:${pid}`;
}

export interface WorkbenchTabGroup {
  tabs: WorkbenchTabId[];
  activeTab: WorkbenchTabId;
}

export interface WorkbenchLayout {
  open: boolean;
  maximized: boolean;
  focus: 0 | 1;
  groups: WorkbenchTabGroup[];
}

const LAYOUTS_KEY = "akashic.herdr.tools.layouts.v2";
const LEGACY_LAYOUTS_KEY = "akashic.herdr.tools.layouts.v1";
const MAX_STORED_SESSIONS = 64;
const MIN_PANEL_WIDTH = 360;
const MIN_CHAT_WIDTH = 420;
const DEFAULT_WIDTH_RATIO = 0.42;

export function isTerminalTabId(id: WorkbenchTabId): boolean {
  return id === "terminal" || id.startsWith("terminal:");
}

function isValidTabId(raw: unknown): raw is WorkbenchTabId {
  if (typeof raw !== "string" || !raw) return false;
  if (raw === "launch" || raw === "files" || raw === "git" || raw === "terminal" || raw === "design") return true;
  if (raw.startsWith("terminal:") && raw.length > 9) return true;
  if (raw.startsWith("file:") && raw.length > 5) return true;
  return false;
}

export function defaultWorkbenchLayout(): WorkbenchLayout {
  return {
    open: false,
    maximized: false,
    focus: 0,
    groups: [{ tabs: ["launch"], activeTab: "launch" }],
  };
}

function normalizeGroups(rawGroups: unknown): WorkbenchTabGroup[] {
  if (!Array.isArray(rawGroups)) return [{ tabs: ["launch"], activeTab: "launch" }];
  const seen = new Set<string>();
  const out: WorkbenchTabGroup[] = [];
  for (const g of rawGroups.slice(0, 2)) {
    if (!g || typeof g !== "object") continue;
    const rec = g as { tabs?: unknown; activeTab?: unknown };
    const tabs: WorkbenchTabId[] = [];
    if (Array.isArray(rec.tabs)) {
      for (const item of rec.tabs) {
        if (!isValidTabId(item)) continue;
        // 非 launch 标签跨组去重；launch 每组最多保留一个
        const dedupeKey = item === "launch" ? `launch:${out.length}` : item;
        if (seen.has(dedupeKey)) continue;
        seen.add(dedupeKey);
        tabs.push(item);
      }
    }
    if (tabs.length === 0) continue;
    const activeTab = isValidTabId(rec.activeTab) && tabs.includes(rec.activeTab) ? rec.activeTab : tabs[0];
    out.push({ tabs, activeTab });
  }
  return out.length > 0 ? out : [{ tabs: ["launch"], activeTab: "launch" }];
}

function cloneLayout(layout: WorkbenchLayout): WorkbenchLayout {
  return {
    open: layout.open,
    maximized: layout.maximized,
    focus: layout.focus === 1 && layout.groups.length > 1 ? 1 : 0,
    groups: layout.groups.map((g) => ({ tabs: [...g.tabs], activeTab: g.activeTab })),
  };
}

function nextTerminalTabId(layout: WorkbenchLayout): WorkbenchTabId {
  const existing = new Set<string>();
  for (const g of layout.groups) {
    for (const t of g.tabs) {
      if (isTerminalTabId(t)) existing.add(t);
    }
  }
  if (!existing.has("terminal")) return "terminal";
  let n = 2;
  while (existing.has(`terminal:${n}`)) n += 1;
  return `terminal:${n}`;
}

/** 1:1 对齐 Akashic conversation_ui openTool：单开工具已打开则切换过去，终端支持多开新实例；当前停在新标签页时原地替换。 */
export function openWorkbenchTool(
  layout: WorkbenchLayout,
  tool: CoreWorkbenchTabId,
  options?: { newInstance?: boolean; groupIndex?: 0 | 1; replaceLaunch?: boolean },
): WorkbenchLayout {
  const next = cloneLayout(layout);
  const targetIdx: 0 | 1 =
    options?.groupIndex !== undefined && next.groups[options.groupIndex]
      ? options.groupIndex
      : next.focus < next.groups.length
        ? next.focus
        : 0;
  const targetGroup = next.groups[targetIdx];

  if (tool !== "terminal" || options?.newInstance === false) {
    for (let gi = 0; gi < next.groups.length; gi += 1) {
      const hit = next.groups[gi].tabs.find((t) => (tool === "terminal" ? isTerminalTabId(t) : t === tool));
      if (hit) {
        // 从新标签页点击已打开的单开工具时撤掉该空白新标签页，避免留空壳
        if (options?.replaceLaunch && targetGroup.activeTab === "launch" && targetGroup.tabs.length > 1) {
          targetGroup.tabs = targetGroup.tabs.filter((t) => t !== "launch");
          targetGroup.activeTab = targetGroup.tabs[0];
        } else if (options?.replaceLaunch && targetGroup.activeTab === "launch" && gi !== targetIdx && next.groups.length > 1) {
          next.groups.splice(targetIdx, 1);
          const adjustedIdx: 0 | 1 = gi > targetIdx ? 0 : (gi as 0 | 1);
          next.groups[adjustedIdx].activeTab = hit;
          next.focus = adjustedIdx;
          next.open = true;
          return next;
        }
        next.groups[gi].activeTab = hit;
        next.focus = gi as 0 | 1;
        next.open = true;
        return next;
      }
    }
  }

  const nextId: WorkbenchTabId = tool === "terminal" ? nextTerminalTabId(next) : tool;
  const curIdx = targetGroup.tabs.indexOf(targetGroup.activeTab);
  if (targetGroup.activeTab === "launch" && curIdx >= 0) {
    targetGroup.tabs.splice(curIdx, 1, nextId);
  } else {
    targetGroup.tabs.splice(curIdx < 0 ? targetGroup.tabs.length : curIdx + 1, 0, nextId);
  }
  targetGroup.activeTab = nextId;
  next.focus = targetIdx;
  next.open = true;
  return next;
}

export function openWorkbenchFile(layout: WorkbenchLayout, spec: string): WorkbenchLayout {
  const clean = spec.trim();
  if (!clean) return layout;
  const tabId: WorkbenchTabId = `file:${clean}`;
  const next = cloneLayout(layout);
  for (let gi = 0; gi < next.groups.length; gi += 1) {
    if (next.groups[gi].tabs.includes(tabId)) {
      next.groups[gi].activeTab = tabId;
      next.focus = gi as 0 | 1;
      next.open = true;
      return next;
    }
  }
  const targetIdx: 0 | 1 = next.focus < next.groups.length ? next.focus : 0;
  const group = next.groups[targetIdx];
  const curIdx = group.tabs.indexOf(group.activeTab);
  if (group.activeTab === "launch" && curIdx >= 0) {
    group.tabs.splice(curIdx, 1, tabId);
  } else {
    group.tabs.splice(curIdx < 0 ? group.tabs.length : curIdx + 1, 0, tabId);
  }
  group.activeTab = tabId;
  next.focus = targetIdx;
  next.open = true;
  return next;
}

/** 1:1 对齐 Akashic openLaunch：当前组已有新标签页则切过去，否则在当前标签后插入新标签页。 */
export function openWorkbenchLaunch(layout: WorkbenchLayout, groupIndex?: 0 | 1): WorkbenchLayout {
  const next = cloneLayout(layout);
  const targetIdx: 0 | 1 =
    groupIndex !== undefined && next.groups[groupIndex]
      ? groupIndex
      : next.focus < next.groups.length
        ? next.focus
        : 0;
  const group = next.groups[targetIdx];
  if (group.tabs.includes("launch")) {
    group.activeTab = "launch";
  } else {
    const curIdx = group.tabs.indexOf(group.activeTab);
    group.tabs.splice(curIdx < 0 ? group.tabs.length : curIdx + 1, 0, "launch");
    group.activeTab = "launch";
  }
  next.focus = targetIdx;
  next.open = true;
  return next;
}

/** 1:1 对齐 Akashic closeTab：关闭标签后邻近标签接管，关空最后一个标签时自动重置为新标签页并收起工作台。 */
export function closeWorkbenchTab(layout: WorkbenchLayout, groupIndex: 0 | 1, tabId: WorkbenchTabId): WorkbenchLayout {
  const next = cloneLayout(layout);
  const group = next.groups[groupIndex];
  if (!group) return next;
  const idx = group.tabs.indexOf(tabId);
  if (idx < 0) return next;
  group.tabs.splice(idx, 1);
  if (group.activeTab === tabId) {
    group.activeTab = group.tabs[idx] ?? group.tabs[idx - 1] ?? "launch";
  }
  if (group.tabs.length === 0) {
    if (next.groups.length > 1) {
      next.groups.splice(groupIndex, 1);
      next.focus = 0;
      return next;
    }
    return {
      open: false,
      maximized: false,
      focus: 0,
      groups: [{ tabs: ["launch"], activeTab: "launch" }],
    };
  }
  return next;
}

/** 1:1 对齐 Akashic toggleSplit：单组→上下分屏（当前标签移入下方或下方开新标签页）；已分屏→合并回上方。 */
export function toggleWorkbenchSplit(layout: WorkbenchLayout): WorkbenchLayout {
  const next = cloneLayout(layout);
  if (next.groups.length > 1) {
    const [upper, lower] = next.groups;
    const lowerActive = next.focus === 1 ? lower.activeTab : null;
    for (const tab of lower.tabs) {
      if (tab === "launch") continue;
      if (!upper.tabs.includes(tab)) upper.tabs.push(tab);
    }
    if (lowerActive && lowerActive !== "launch" && upper.tabs.includes(lowerActive)) {
      upper.activeTab = lowerActive;
    }
    next.groups = [upper];
    next.focus = 0;
    return next;
  }
  const upper = next.groups[0];
  let moving: WorkbenchTabId = "launch";
  if (upper.tabs.length >= 2) {
    const idx = upper.tabs.indexOf(upper.activeTab);
    if (idx >= 0) {
      moving = upper.tabs[idx];
      upper.tabs.splice(idx, 1);
      upper.activeTab = upper.tabs[idx] ?? upper.tabs[idx - 1] ?? "launch";
    }
  }
  next.groups.push({ tabs: [moving], activeTab: moving });
  next.focus = 1;
  return next;
}

/** 标签拖拽重排（支持组内排序与上下分屏跨组搬移）。 */
export function moveWorkbenchTab(
  layout: WorkbenchLayout,
  fromGroup: 0 | 1,
  tabId: WorkbenchTabId,
  toGroup: 0 | 1,
  beforeTabId: WorkbenchTabId | null,
): WorkbenchLayout {
  const next = cloneLayout(layout);
  const src = next.groups[fromGroup];
  const dst = next.groups[toGroup];
  if (!src || !dst || tabId === beforeTabId) return next;
  const srcIdx = src.tabs.indexOf(tabId);
  if (srcIdx < 0) return next;
  src.tabs.splice(srcIdx, 1);
  if (src.activeTab === tabId) {
    src.activeTab = src.tabs[srcIdx] ?? src.tabs[srcIdx - 1] ?? "launch";
  }
  // 跨组目标已有 launch 时去重
  const dupIdx = dst.tabs.indexOf(tabId);
  if (dupIdx >= 0) dst.tabs.splice(dupIdx, 1);
  const at = beforeTabId ? dst.tabs.indexOf(beforeTabId) : -1;
  dst.tabs.splice(at < 0 ? dst.tabs.length : at, 0, tabId);
  dst.activeTab = tabId;
  if (src.tabs.length === 0 && next.groups.length > 1) {
    next.groups.splice(fromGroup, 1);
    next.focus = 0;
  } else {
    next.focus = toGroup;
  }
  return next;
}

export function isWorkbenchToolVisible(layout: WorkbenchLayout, tabId: WorkbenchTabId): boolean {
  if (!layout.open) return false;
  return layout.groups.some((g) => g.activeTab === tabId);
}

// Codex 20×20 右栏图标：与 Akashic conversation_ui 顶栏工作台开关逐像素一致。
export const WORKBENCH_TOGGLE_SVG =
  '<svg viewBox="0 0 20 20" fill="none" data-icon="fill" aria-hidden="true"><path fill-rule="evenodd" clip-rule="evenodd" d="M5.5 2.877C3.476 2.877 1.835 4.518 1.835 6.542V13.459C1.835 15.483 3.476 17.124 5.5 17.124H14.5C16.524 17.124 18.165 15.483 18.165 13.459V6.542C18.165 4.518 16.524 2.877 14.5 2.877H5.5ZM11.835 15.794H5.5C4.21 15.794 3.165 14.748 3.165 13.459V6.542C3.165 5.252 4.21 4.207 5.5 4.207H11.835V15.794ZM14.5 4.207C15.79 4.207 16.835 5.252 16.835 6.542V13.459C16.835 14.748 15.79 15.794 14.5 15.794H13.165V4.207H14.5Z" fill="currentColor"/></svg>';

interface StoredLayoutEntry extends WorkbenchLayout {
  at: number;
}

let layoutCache: Record<string, StoredLayoutEntry> | null = null;

function loadLayouts(): Record<string, StoredLayoutEntry> {
  if (layoutCache) return layoutCache;
  let raw: string | null = null;
  try {
    raw = window.sessionStorage.getItem(LAYOUTS_KEY) ?? window.localStorage.getItem(LAYOUTS_KEY);
    if (!raw) {
      const legacy = window.sessionStorage.getItem(LEGACY_LAYOUTS_KEY) ?? window.localStorage.getItem(LEGACY_LAYOUTS_KEY);
      if (legacy) {
        const parsedLegacy = JSON.parse(legacy) as Record<string, { open?: boolean; activeTab?: string; fileTabs?: string[]; at?: number }>;
        if (parsedLegacy && typeof parsedLegacy === "object" && !Array.isArray(parsedLegacy)) {
          const migrated: Record<string, StoredLayoutEntry> = {};
          for (const [k, item] of Object.entries(parsedLegacy)) {
            if (!item || typeof item !== "object") continue;
            const active = isValidTabId(item.activeTab) ? item.activeTab : "launch";
            const files = Array.isArray(item.fileTabs)
              ? item.fileTabs.filter((x): x is string => typeof x === "string" && x.length > 0).map((f) => `file:${f}` as WorkbenchTabId)
              : [];
            const tabs: WorkbenchTabId[] = active === "launch" ? ["launch"] : [active];
            for (const f of files) {
              if (!tabs.includes(f)) tabs.push(f);
            }
            migrated[k] = {
              open: item.open === true,
              maximized: false,
              focus: 0,
              groups: [{ tabs, activeTab: active }],
              at: Number.isFinite(item.at) ? Number(item.at) : 0,
            };
          }
          layoutCache = migrated;
          return migrated;
        }
      }
    }
  } catch {
    raw = null;
  }
  const map: Record<string, StoredLayoutEntry> = {};
  if (raw) {
    try {
      const parsed = JSON.parse(raw) as unknown;
      if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
        for (const [key, item] of Object.entries(parsed as Record<string, unknown>)) {
          if (!item || typeof item !== "object") continue;
          const rec = item as Partial<StoredLayoutEntry>;
          const groups = normalizeGroups(rec.groups);
          map[key] = {
            open: rec.open === true,
            maximized: false,
            focus: rec.focus === 1 && groups.length > 1 ? 1 : 0,
            groups,
            at: Number.isFinite(rec.at) ? Number(rec.at) : 0,
          };
        }
      }
    } catch {
      // 忽略损坏数据
    }
  }
  layoutCache = map;
  return map;
}

export function readWorkbenchLayout(sessionKey: string): WorkbenchLayout {
  const map = loadLayouts();
  const hit = map[sessionKey];
  if (!hit) return defaultWorkbenchLayout();
  hit.at = Date.now();
  return cloneLayout(hit);
}

export function saveWorkbenchLayout(sessionKey: string, layout: WorkbenchLayout): void {
  if (!sessionKey) return;
  const map = loadLayouts();
  map[sessionKey] = { ...cloneLayout(layout), maximized: false, at: Date.now() };
  const keys = Object.keys(map);
  if (keys.length > MAX_STORED_SESSIONS) {
    keys
      .sort((a, b) => map[a].at - map[b].at)
      .slice(0, keys.length - MAX_STORED_SESSIONS)
      .forEach((k) => {
        delete map[k];
      });
  }
  const serialized = JSON.stringify(map);
  try {
    window.sessionStorage.setItem(LAYOUTS_KEY, serialized);
  } catch {
    // 忽略
  }
  try {
    window.localStorage.setItem(LAYOUTS_KEY, serialized);
  } catch {
    // 忽略
  }
}

function basename(path: string): string {
  const trimmed = path.replace(/\/+$/, "");
  const idx = trimmed.lastIndexOf("/");
  return idx >= 0 ? trimmed.slice(idx + 1) : trimmed;
}

function formatBytes(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes <= 0) return "";
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
}

async function copyText(text: string): Promise<boolean> {
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch {
    // fallback
  }
  try {
    const area = document.createElement("textarea");
    area.value = text;
    area.setAttribute("readonly", "true");
    area.style.position = "fixed";
    area.style.opacity = "0";
    document.body.append(area);
    area.select();
    const ok = document.execCommand("copy");
    area.remove();
    return ok;
  } catch {
    return false;
  }
}

function FilesTabIcon() {
  return (
    <svg viewBox="0 0 16 16" fill="none" data-icon="fill" aria-hidden="true">
      <path
        fillRule="evenodd"
        clipRule="evenodd"
        d="M5.559 2.141C6.065 2.141 6.558 2.302 6.967 2.599L7.818 3.219C8.047 3.385 8.324 3.475 8.607 3.475H11.967C13.287 3.475 14.358 4.546 14.358 5.867V11.467C14.358 12.787 13.287 13.858 11.967 13.858H4.033C2.712 13.858 1.641 12.787 1.641 11.467V4.533C1.642 3.212 2.712 2.142 4.033 2.141H5.559ZM2.692 7.859V11.467C2.692 12.207 3.292 12.808 4.033 12.808H11.967C12.708 12.808 13.308 12.208 13.308 11.467V7.859H2.692ZM4.033 3.192C3.292 3.192 2.692 3.792 2.692 4.533V6.808H13.308V5.867C13.308 5.126 12.708 4.525 11.967 4.525H8.607C8.102 4.525 7.609 4.365 7.2 4.068L6.348 3.448C6.119 3.281 5.843 3.192 5.559 3.192H4.033Z"
        fill="currentColor"
      />
    </svg>
  );
}

function GitTabIcon() {
  return (
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.75" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <circle cx="6" cy="6" r="3" />
      <circle cx="18" cy="18" r="3" />
      <path d="M6 9v6a3 3 0 0 0 3 3h6" />
      <path d="M18 15V9a3 3 0 0 0-3-3h-2" />
    </svg>
  );
}

function TerminalTabIcon() {
  return (
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.75" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <polyline points="4 17 10 11 4 5" />
      <line x1="12" x2="20" y1="19" y2="19" />
    </svg>
  );
}

function FileDocIcon({ name }: { name: string }) {
  const isImg = /\.(png|jpe?g|webp|gif|svg|bmp|ico|avif)$/i.test(name);
  if (isImg) {
    return (
      <svg className="herdr-wb-entry-icon is-image" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.75" aria-hidden="true">
        <rect x="3" y="4" width="18" height="16" rx="2" />
        <circle cx="8.5" cy="9.5" r="1.5" />
        <path d="m21 16-5-5-6 6-2-2-5 5" strokeLinecap="round" strokeLinejoin="round" />
      </svg>
    );
  }
  const isMd = /\.(md|mdx|markdown)$/i.test(name);
  const isCode = /\.(tsx?|jsx?|mjs|cjs|py|go|rs|java|c|cpp|h|hpp|css|scss|html?|json|toml|ya?ml|sh|sql)$/i.test(name);
  const toneClass = isMd ? " is-md" : isCode ? " is-code" : " is-plain";
  return (
    <svg className={`herdr-wb-entry-icon${toneClass}`} viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.75" aria-hidden="true">
      <path d="M14 2H7a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V7z" strokeLinejoin="round" />
      <path d="M14 2v5h5" strokeLinejoin="round" />
    </svg>
  );
}

function FolderRowIcon() {
  return (
    <svg className="herdr-wb-entry-icon is-folder" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.75" aria-hidden="true">
      <path d="M3 7.5A2.5 2.5 0 0 1 5.5 5H10l2 2h6.5A2.5 2.5 0 0 1 21 9.5v8a2.5 2.5 0 0 1-2.5 2.5h-13A2.5 2.5 0 0 1 3 17.5Z" strokeLinejoin="round" />
    </svg>
  );
}

const CODE_LINE_WINDOW = 1000;

function parseFileTabSpec(spec: string): { relPath: string; commit: string } {
  const m = /^(.*)@([0-9a-fA-F]{7,40})$/.exec(spec);
  if (m && m[1]) return { relPath: m[1], commit: m[2] };
  return { relPath: spec, commit: "" };
}

function dynamicCodeFence(excerpt: string): string {
  const runs = excerpt.match(/`+/g);
  const longest = runs ? Math.max(...runs.map((r) => r.length)) : 0;
  return "`".repeat(Math.max(3, longest + 1));
}

function renderInlineMarkdown(text: string): ReactNode[] {
  const out: ReactNode[] = [];
  const tokenRe = /`([^`]+)`|\[([^\]]+)\]\((https?:\/\/[^)\s]+)\)|\*\*([^*]+)\*\*/g;
  let last = 0;
  let k = 0;
  let m: RegExpExecArray | null;
  while ((m = tokenRe.exec(text)) !== null) {
    if (m.index > last) out.push(text.slice(last, m.index));
    if (m[1] !== undefined) {
      out.push(<code key={k++} className="herdr-wb-md-inline-code">{m[1]}</code>);
    } else if (m[2] !== undefined && m[3] !== undefined) {
      out.push(
        <a key={k++} href={m[3]} target="_blank" rel="noopener noreferrer" className="herdr-wb-md-link">
          {m[2]}
        </a>,
      );
    } else if (m[4] !== undefined) {
      out.push(<strong key={k++}>{m[4]}</strong>);
    }
    last = tokenRe.lastIndex;
  }
  if (last < text.length) out.push(text.slice(last));
  return out;
}

function SafeMarkdownView({ text }: { text: string }) {
  const blocks = useMemo(() => {
    const rawLines = text.split("\n");
    const items: (
      | { kind: "code"; lang: string; code: string }
      | { kind: "heading"; level: 2 | 3 | 4; text: string }
      | { kind: "quote"; text: string }
      | { kind: "li"; text: string }
      | { kind: "p"; text: string }
      | { kind: "gap" }
    )[] = [];
    let i = 0;
    while (i < rawLines.length) {
      const ln = rawLines[i];
      const fence = /^(`{3,}|~{3,})(.*)$/.exec(ln.trimStart());
      if (fence) {
        const delim = fence[1][0];
        const minLen = fence[1].length;
        const lang = fence[2].trim();
        const buf: string[] = [];
        i += 1;
        while (i < rawLines.length) {
          const close = rawLines[i].trim();
          if (close.length >= minLen && [...close].every((ch) => ch === delim)) {
            i += 1;
            break;
          }
          buf.push(rawLines[i]);
          i += 1;
        }
        items.push({ kind: "code", lang, code: buf.join("\n") });
        continue;
      }
      if (ln.startsWith("### ")) items.push({ kind: "heading", level: 4, text: ln.slice(4) });
      else if (ln.startsWith("## ")) items.push({ kind: "heading", level: 3, text: ln.slice(3) });
      else if (ln.startsWith("# ")) items.push({ kind: "heading", level: 2, text: ln.slice(2) });
      else if (ln.startsWith("> ")) items.push({ kind: "quote", text: ln.slice(2) });
      else if (/^\s*[-*+]\s+/.test(ln)) items.push({ kind: "li", text: ln.replace(/^\s*[-*+]\s+/, "") });
      else if (!ln.trim()) items.push({ kind: "gap" });
      else items.push({ kind: "p", text: ln });
      i += 1;
    }
    return items;
  }, [text]);

  return (
    <article className="herdr-wb-md-prose">
      {blocks.map((b, idx) => {
        if (b.kind === "code") {
          return (
            <pre key={idx} className="herdr-wb-md-code" data-lang={b.lang || undefined}>
              <code>{b.code}</code>
            </pre>
          );
        }
        if (b.kind === "heading") {
          if (b.level === 2) return <h2 key={idx}>{renderInlineMarkdown(b.text)}</h2>;
          if (b.level === 3) return <h3 key={idx}>{renderInlineMarkdown(b.text)}</h3>;
          return <h4 key={idx}>{renderInlineMarkdown(b.text)}</h4>;
        }
        if (b.kind === "quote") return <blockquote key={idx} className="herdr-wb-md-quote">{renderInlineMarkdown(b.text)}</blockquote>;
        if (b.kind === "li") return <p key={idx} className="herdr-wb-md-li">• {renderInlineMarkdown(b.text)}</p>;
        if (b.kind === "gap") return <div key={idx} className="herdr-wb-md-gap" />;
        return <p key={idx}>{renderInlineMarkdown(b.text)}</p>;
      })}
    </article>
  );
}

/** 渲染单个工作区文件（代码带行号/增量行窗与选行引用、安全 Markdown 阅读、按版本自动释放的光栅图片预览、二进制提示）。 */
function WorkspaceFileView({
  api,
  machineId,
  cwd,
  relPath,
  commit = "",
  visualsEnabled = true,
  designEnabled = false,
  onPublishToDesign,
  onBack,
  onPinTab,
  onOpenImage,
  onSendRef,
}: {
  api: HerdrApi;
  machineId: string;
  cwd: string;
  relPath: string;
  commit?: string;
  visualsEnabled?: boolean;
  designEnabled?: boolean;
  onPublishToDesign?: (relPath: string, title?: string) => Promise<void>;
  onBack?: () => void;
  onPinTab?: (path: string) => void;
  onOpenImage: (url: string, revokeOnClose?: boolean) => void;
  onSendRef?: (refText: string) => void;
}) {
  const [file, setFile] = useState<WorkspaceFileResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [imgUrl, setImgUrl] = useState("");
  const [imgError, setImgError] = useState("");
  const imgBlobRef = useRef<Blob | null>(null);
  const [rawMode, setRawMode] = useState(false);
  const [publishingDesign, setPublishingDesign] = useState(false);
  const [publishError, setPublishError] = useState("");
  const [selRange, setSelRange] = useState<{ start: number; end: number } | null>(null);
  const [visibleLineLimit, setVisibleLineLimit] = useState(CODE_LINE_WINDOW);
  const [copied, setCopied] = useState(false);
  const [refFeedback, setRefFeedback] = useState("");
  const copyTimerRef = useRef(0);
  const refTimerRef = useRef(0);

  useEffect(() => {
    return () => {
      window.clearTimeout(copyTimerRef.current);
      window.clearTimeout(refTimerRef.current);
    };
  }, []);

  useEffect(() => {
    let alive = true;
    const ac = new AbortController();
    let localUrl = "";
    window.clearTimeout(copyTimerRef.current);
    window.clearTimeout(refTimerRef.current);
    setCopied(false);
    setRefFeedback("");
    setLoading(true);
    setError("");
    setImgError("");
    setFile(null);
    setImgUrl("");
    imgBlobRef.current = null;
    setSelRange(null);
    setRawMode(false);
    setVisibleLineLimit(CODE_LINE_WINDOW);
    void api
      .workspaceFile(machineId, cwd, relPath, 262_144, commit)
      .then((res) => {
        if (!alive) return;
        setFile(res);
        if (res.is_image && !commit) {
          void api
            .fetchWorkspaceImageBlob(machineId, cwd, res.path, ac.signal)
            .then((blob) => {
              if (!alive) return;
              imgBlobRef.current = blob;
              localUrl = URL.createObjectURL(blob);
              setImgUrl(localUrl);
            })
            .catch((imgErr) => {
              if (!alive || ac.signal.aborted) return;
              setImgError(imgErr instanceof Error ? imgErr.message : String(imgErr));
            });
        }
      })
      .catch((err) => {
        if (alive) setError(err instanceof Error ? err.message : String(err));
      })
      .finally(() => {
        if (alive) setLoading(false);
      });
    return () => {
      alive = false;
      ac.abort();
      imgBlobRef.current = null;
      if (localUrl) URL.revokeObjectURL(localUrl);
    };
  }, [api, machineId, cwd, relPath, commit]);

  const lines = useMemo(() => (file && !file.is_binary ? file.text.split("\n") : []), [file]);
  const shownLines = useMemo(() => lines.slice(0, visibleLineLimit), [lines, visibleLineLimit]);

  const handleLineClick = (lineNo: number, shift: boolean) => {
    setSelRange((prev) => {
      if (shift && prev) {
        return { start: Math.min(prev.start, lineNo), end: Math.max(prev.end, lineNo) };
      }
      if (prev && prev.start === lineNo && prev.end === lineNo) return null;
      return { start: lineNo, end: lineNo };
    });
  };

  const buildRefSnippet = () => {
    if (!file) return "";
    const labelPath = commit ? `${file.path}@${commit.slice(0, 7)}` : file.path;
    if (selRange) {
      const a = Math.max(1, selRange.start);
      const b = Math.min(lines.length, selRange.end);
      const tag = a === b ? `@${labelPath}:${a}` : `@${labelPath}:${a}-${b}`;
      const excerpt = lines.slice(a - 1, b).join("\n");
      const fence = dynamicCodeFence(excerpt);
      return `> ${tag}\n${fence}\n${excerpt}\n${fence}`;
    }
    return `@${labelPath}`;
  };

  return (
    <div className="herdr-wb-file-view">
      <header className="herdr-wb-subbar">
        <div className="herdr-wb-subbar-left">
          {onBack ? (
            <button type="button" className="herdr-wb-icon-btn" onClick={onBack} title="返回目录" aria-label="返回目录">
              <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
                <path d="m15 18-6-6 6-6" />
              </svg>
            </button>
          ) : null}
          <span className="herdr-wb-file-path" title={commit ? `${relPath} @ ${commit}` : relPath}>
            {commit ? `${relPath} @ ${commit.slice(0, 7)}` : relPath}
          </span>
          {file ? <span className="herdr-wb-meta-pill">{formatBytes(file.size)}</span> : null}
          {file?.truncated ? <span className="herdr-wb-meta-pill is-warn">已截断前 256 KB</span> : null}
        </div>
        <div className="herdr-wb-subbar-right">
          {file && !file.is_binary && /\.html?$/i.test(file.name) ? (
            <>
              {visualsEnabled ? (
                <button
                  type="button"
                  className={`herdr-wb-text-btn${rawMode ? " is-active" : ""}`}
                  onClick={() => setRawMode((v) => !v)}
                >
                  {rawMode ? "预览" : "源码"}
                </button>
              ) : null}
              {designEnabled && onPublishToDesign && !commit ? (
                <button
                  type="button"
                  className="herdr-wb-text-btn"
                  disabled={publishingDesign}
                  title="将此 HTML 发布到右侧「设计」工作台预览"
                  onClick={() => {
                    setPublishError("");
                    setPublishingDesign(true);
                    void onPublishToDesign(relPath, file.name.replace(/\.html?$/i, ""))
                      .catch((err) => setPublishError(err instanceof Error ? err.message : String(err)))
                      .finally(() => setPublishingDesign(false));
                  }}
                >
                  {publishingDesign ? "发布中…" : "发到设计"}
                </button>
              ) : null}
            </>
          ) : null}
          {file?.is_markdown ? (
            <button
              type="button"
              className={`herdr-wb-text-btn${rawMode ? " is-active" : ""}`}
              onClick={() => setRawMode((v) => !v)}
            >
              {rawMode ? "阅读" : "源码"}
            </button>
          ) : null}
          {onPinTab ? (
            <button
              type="button"
              className="herdr-wb-text-btn"
              title="固定为独立标签页"
              onClick={() => onPinTab(commit ? `${relPath}@${commit}` : relPath)}
            >
              独立标签
            </button>
          ) : null}
          {file && !file.is_binary ? (
            <button
              type="button"
              className="herdr-wb-text-btn"
              onClick={() => {
                const text = selRange ? lines.slice(selRange.start - 1, selRange.end).join("\n") : file.text;
                void copyText(text).then((ok) => {
                  if (!ok) return;
                  setCopied(true);
                  window.clearTimeout(copyTimerRef.current);
                  copyTimerRef.current = window.setTimeout(() => setCopied(false), 1600);
                });
              }}
            >
              {copied ? "已复制" : selRange ? `复制 L${selRange.start}${selRange.end > selRange.start ? `-${selRange.end}` : ""}` : "复制"}
            </button>
          ) : null}
          {file ? (
            <button
              type="button"
              className="herdr-wb-text-btn"
              title={selRange ? "复制选区引用或发给当前 Agent" : "复制 @路径 引用"}
              onClick={() => {
                const snippet = buildRefSnippet();
                if (onSendRef) {
                  onSendRef(snippet);
                  setRefFeedback("已引用");
                  window.clearTimeout(refTimerRef.current);
                  refTimerRef.current = window.setTimeout(() => setRefFeedback(""), 1600);
                } else {
                  void copyText(snippet).then((ok) => {
                    if (!ok) return;
                    setRefFeedback("已复制引用");
                    window.clearTimeout(refTimerRef.current);
                    refTimerRef.current = window.setTimeout(() => setRefFeedback(""), 1600);
                  });
                }
              }}
            >
              {refFeedback || (selRange ? "引用选区" : "@引用")}
            </button>
          ) : null}
        </div>
      </header>

      {publishError ? (
        <p className="herdr-visual-error" role="alert">
          发布到设计工作台失败：{publishError}
        </p>
      ) : null}

      <div className="herdr-wb-file-body">
        {loading ? (
          <p className="herdr-wb-state">正在读取文件…</p>
        ) : error ? (
          <p className="herdr-wb-state is-error">{error}</p>
        ) : !file ? null : file.is_image ? (
          <div className="herdr-wb-image-stage">
            {imgError ? (
              <p className="herdr-wb-state is-error">{imgError}</p>
            ) : imgUrl ? (
              <button
                type="button"
                className="herdr-wb-image-btn"
                onClick={() => {
                  const blob = imgBlobRef.current;
                  if (blob) onOpenImage(URL.createObjectURL(blob), true);
                  else onOpenImage(imgUrl, false);
                }}
              >
                <img src={imgUrl} alt={file.name} />
              </button>
            ) : (
              <p className="herdr-wb-state">正在载入图片…</p>
            )}
          </div>
        ) : file.is_binary ? (
          <div className="herdr-wb-binary-card">
            <strong>{file.name}</strong>
            <span>{file.mime}</span>
            <span>{formatBytes(file.size)} · 二进制文件暂不支持文本预览</span>
          </div>
        ) : file.is_markdown && !rawMode ? (
          <SafeMarkdownView text={file.text} />
        ) : visualsEnabled && /\.html?$/i.test(file.name) && !rawMode ? (
          <div className="herdr-wb-html-preview">
            <HerdrVisualFrame html={file.text} title={file.name} fillHeight />
          </div>
        ) : (
          <div className="herdr-wb-code-table" role="region" aria-label={`${file.name} 代码内容`}>
            {shownLines.map((line, i) => {
              const lineNo = i + 1;
              const selected = Boolean(selRange && lineNo >= selRange.start && lineNo <= selRange.end);
              return (
                <div key={lineNo} className={`herdr-wb-code-row${selected ? " is-selected" : ""}`}>
                  <button
                    type="button"
                    className="herdr-wb-code-num"
                    title="点击选中行（Shift+点击选区间）"
                    onClick={(ev) => handleLineClick(lineNo, ev.shiftKey)}
                  >
                    {lineNo}
                  </button>
                  <span className="herdr-wb-code-text">{line || " "}</span>
                </div>
              );
            })}
            {lines.length > shownLines.length ? (
              <div className="herdr-wb-load-more">
                <button
                  type="button"
                  className="herdr-wb-text-btn"
                  onClick={() => setVisibleLineLimit((n) => n + CODE_LINE_WINDOW)}
                >
                  显示更多行（当前 {shownLines.length} / {lines.length}）
                </button>
              </div>
            ) : null}
          </div>
        )}
      </div>
    </div>
  );
}

/** 文件浏览标签：支持本机与 SSH 远端目录树懒加载、搜索过滤、宽屏双栏预览与窄屏下钻。 */
function FilesTabPanel({
  api,
  machine,
  cwd,
  wide,
  visualsEnabled,
  designEnabled,
  onPublishToDesign,
  initialFile,
  onClearInitialFile,
  onPinFileTab,
  onOpenImage,
  onSendRef,
}: {
  api: HerdrApi;
  machine: HerdrMachineMeta;
  cwd: string;
  wide: boolean;
  visualsEnabled?: boolean;
  designEnabled?: boolean;
  onPublishToDesign?: (relPath: string, title?: string) => Promise<void>;
  initialFile?: string | null;
  onClearInitialFile?: () => void;
  onPinFileTab: (path: string) => void;
  onOpenImage: (url: string, revokeOnClose?: boolean) => void;
  onSendRef?: (refText: string) => void;
}) {
  const [curDir, setCurDir] = useState("");
  const [tree, setTree] = useState<WorkspaceTreeResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const [showHidden, setShowHidden] = useState(false);
  const [filterOpen, setFilterOpen] = useState(false);
  const [filter, setFilter] = useState("");
  const [selectedFile, setSelectedFile] = useState<string | null>(null);
  const [refreshTick, setRefreshTick] = useState(0);

  useEffect(() => {
    setCurDir("");
    setSelectedFile(null);
    setFilter("");
    setFilterOpen(false);
  }, [machine.id, cwd]);

  useEffect(() => {
    if (!initialFile) return;
    setSelectedFile(initialFile);
    const slash = initialFile.lastIndexOf("/");
    setCurDir(slash > 0 ? initialFile.slice(0, slash) : "");
    onClearInitialFile?.();
  }, [initialFile, onClearInitialFile]);

  useEffect(() => {
    if (!cwd || !machine.online) {
      setTree(null);
      return;
    }
    let alive = true;
    setLoading(true);
    setError("");
    void api
      .workspaceTree(machine.id, cwd, curDir, showHidden)
      .then((res) => {
        if (alive) setTree(res);
      })
      .catch((err) => {
        if (alive) setError(err instanceof Error ? err.message : String(err));
      })
      .finally(() => {
        if (alive) setLoading(false);
      });
    return () => {
      alive = false;
    };
  }, [api, machine.id, machine.online, cwd, curDir, showHidden, refreshTick]);

  const crumbs = useMemo(() => {
    const parts = curDir ? curDir.split("/").filter(Boolean) : [];
    const list: { label: string; dir: string }[] = [{ label: basename(cwd) || "/", dir: "" }];
    let acc = "";
    for (const part of parts) {
      acc = acc ? `${acc}/${part}` : part;
      list.push({ label: part, dir: acc });
    }
    return list;
  }, [cwd, curDir]);

  const visibleEntries = useMemo(() => {
    const raw = tree?.entries ?? [];
    const q = filter.trim().toLowerCase();
    if (!q) return raw;
    return raw.filter((e) => e.name.toLowerCase().includes(q));
  }, [tree, filter]);

  if (!cwd) {
    return <p className="herdr-wb-state">当前会话未绑定工作目录，请先选择带项目目录的会话。</p>;
  }
  if (!machine.online) {
    return <p className="herdr-wb-state is-error">机器「{machine.label}」离线，无法读取远端文件。</p>;
  }

  // 窄面板下打开文件时整面切换为文件预览（带返回按钮）；宽面板 ≥640px 时左右双栏
  if (selectedFile && !wide) {
    return (
      <WorkspaceFileView
        api={api}
        machineId={machine.id}
        cwd={cwd}
        relPath={selectedFile}
        visualsEnabled={visualsEnabled}
        designEnabled={designEnabled}
        onPublishToDesign={onPublishToDesign}
        onBack={() => setSelectedFile(null)}
        onPinTab={onPinFileTab}
        onOpenImage={onOpenImage}
        onSendRef={onSendRef}
      />
    );
  }

  return (
    <div className={`herdr-wb-files-layout${wide && selectedFile ? " is-split" : ""}`}>
      <div className="herdr-wb-files-browser">
        <header className="herdr-wb-subbar herdr-wb-files-bar">
          <div className="herdr-wb-location" aria-label="当前路径">
            <span className="herdr-wb-machine-tag" title={machine.ssh_target || "local"}>
              {machine.transport === "ssh" ? `SSH · ${machine.label}` : machine.label}
            </span>
            <div className="herdr-wb-crumbs">
              {crumbs.map((c, idx) => (
                <span key={c.dir || "root"} className="herdr-wb-crumb-item">
                  {idx > 0 ? <span className="herdr-wb-crumb-sep">/</span> : null}
                  <button
                    type="button"
                    className={`herdr-wb-crumb-btn${idx === crumbs.length - 1 ? " is-current" : ""}`}
                    onClick={() => setCurDir(c.dir)}
                  >
                    {c.label}
                  </button>
                </span>
              ))}
            </div>
          </div>
          <div className="herdr-wb-subbar-right">
            {tree?.parent !== null && tree?.parent !== undefined ? (
              <button
                type="button"
                className="herdr-wb-icon-btn"
                title="返回上级目录"
                aria-label="返回上级目录"
                onClick={() => setCurDir(tree.parent ?? "")}
              >
                <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
                  <path d="M12 19V5M5 12l7-7 7 7" />
                </svg>
              </button>
            ) : null}
            <button
              type="button"
              className={`herdr-wb-icon-btn${filterOpen || filter ? " is-active" : ""}`}
              title="筛选当前目录"
              aria-label="筛选当前目录"
              aria-pressed={filterOpen || Boolean(filter)}
              onClick={() => {
                if (filterOpen && !filter) setFilterOpen(false);
                else setFilterOpen((v) => !v);
              }}
            >
              <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" aria-hidden="true">
                <circle cx="11" cy="11" r="7" />
                <path d="m20 20-3.5-3.5" />
              </svg>
            </button>
            <button
              type="button"
              className={`herdr-wb-icon-btn${showHidden ? " is-active" : ""}`}
              title={showHidden ? "隐藏点文件" : "显示隐藏文件"}
              aria-label="切换隐藏文件"
              aria-pressed={showHidden}
              onClick={() => setShowHidden((v) => !v)}
            >
              <span className="herdr-wb-dotfile-glyph">.*</span>
            </button>
            <button
              type="button"
              className="herdr-wb-icon-btn"
              title="刷新目录"
              aria-label="刷新目录"
              onClick={() => setRefreshTick((n) => n + 1)}
            >
              <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
                <path d="M21 12a9 9 0 1 1-2.6-6.4L21 8" />
                <path d="M21 3v5h-5" />
              </svg>
            </button>
          </div>
        </header>

        {filterOpen || filter ? (
          <div className="herdr-wb-filter-bar">
            <input
              type="search"
              autoFocus
              value={filter}
              placeholder="筛选当前目录文件名…"
              aria-label="筛选当前目录文件名"
              onChange={(ev) => setFilter(ev.target.value)}
              onKeyDown={(ev) => {
                if (ev.key === "Escape") {
                  if (filter) setFilter("");
                  else setFilterOpen(false);
                }
              }}
            />
          </div>
        ) : null}
        {tree?.truncated ? (
          <p className="herdr-wb-trunc-note">
            当前目录项较多，已展示前 {tree.entries.length} 项{tree.total ? `（共 ${tree.total} 项）` : ""}
          </p>
        ) : null}

        <div className="herdr-wb-entry-list" role="list">
          {loading && !tree ? (
            <p className="herdr-wb-state">正在读取目录…</p>
          ) : error ? (
            <p className="herdr-wb-state is-error">{error}</p>
          ) : visibleEntries.length === 0 ? (
            <p className="herdr-wb-state">{filter ? "没有匹配的文件" : "空目录"}</p>
          ) : (
            visibleEntries.map((entry: WorkspaceEntry) => {
              const active = entry.kind === "file" && selectedFile === entry.path;
              return (
                <button
                  key={entry.path}
                  type="button"
                  role="listitem"
                  className={`herdr-wb-entry-row${active ? " is-active" : ""}`}
                  title={entry.path}
                  onClick={() => {
                    if (entry.kind === "directory") {
                      setCurDir(entry.path);
                      setFilter("");
                    } else {
                      setSelectedFile(entry.path);
                    }
                  }}
                >
                  <span className="herdr-wb-entry-main">
                    {entry.kind === "directory" ? <FolderRowIcon /> : <FileDocIcon name={entry.name} />}
                    <span className="herdr-wb-entry-name">{entry.name}</span>
                  </span>
                  <span className="herdr-wb-entry-meta">
                    {entry.kind === "directory" ? (
                      <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
                        <path d="m9 18 6-6-6-6" />
                      </svg>
                    ) : (
                      formatBytes(entry.size)
                    )}
                  </span>
                </button>
              );
            })
          )}
        </div>
      </div>

      {wide && selectedFile ? (
        <div className="herdr-wb-files-preview">
          <WorkspaceFileView
            api={api}
            machineId={machine.id}
            cwd={cwd}
            relPath={selectedFile}
            visualsEnabled={visualsEnabled}
            designEnabled={designEnabled}
            onPublishToDesign={onPublishToDesign}
            onPinTab={onPinFileTab}
            onOpenImage={onOpenImage}
            onSendRef={onSendRef}
          />
        </div>
      ) : null}
    </div>
  );
}

interface ParsedDiffRow {
  kind: "meta" | "hunk" | "add" | "del" | "ctx";
  text: string;
  oldLine: number | null;
  newLine: number | null;
}

function parseUnifiedDiff(patch: string): ParsedDiffRow[] {
  const rows: ParsedDiffRow[] = [];
  let left = 0;
  let right = 0;
  let inHunk = false;
  for (const text of patch.split("\n")) {
    const hunk = /^@@ -(\d+)(?:,\d+)? \+(\d+)/.exec(text);
    if (text.startsWith("diff --git ")) inHunk = false;
    if (hunk) {
      left = Number(hunk[1]);
      right = Number(hunk[2]);
      inHunk = true;
      rows.push({ kind: "hunk", text, oldLine: null, newLine: null });
    } else if (!inHunk) {
      if (/^(new|deleted) file mode|^Binary files/.test(text)) {
        rows.push({ kind: "meta", text, oldLine: null, newLine: null });
      }
    } else if (text.startsWith("+")) {
      rows.push({ kind: "add", text, oldLine: null, newLine: right++ });
    } else if (text.startsWith("-")) {
      rows.push({ kind: "del", text, oldLine: left++, newLine: null });
    } else if (text.startsWith(" ")) {
      rows.push({ kind: "ctx", text, oldLine: left++, newLine: right++ });
    } else if (text) {
      rows.push({ kind: "meta", text, oldLine: null, newLine: null });
    }
  }
  return rows;
}

/** Git 改动与 Diff 标签（对齐 Akashic workspace_changes + Alma artifacts_git，支持本机与 SSH 远端）。 */
function GitTabPanel({
  api,
  machine,
  cwd,
  active,
  initialFile,
  onClearInitialFile,
  onOpenInFiles,
}: {
  api: HerdrApi;
  machine: HerdrMachineMeta;
  cwd: string;
  active: boolean;
  initialFile?: string | null;
  onClearInitialFile?: () => void;
  onOpenInFiles: (relPath: string, commit?: string) => void;
}) {
  const [scope, setScope] = useState("wt");
  const [status, setStatus] = useState<GitStatusResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const [filter, setFilter] = useState("");
  const [selectedPath, setSelectedPath] = useState<string>("");
  const [missingFocusPath, setMissingFocusPath] = useState<string>("");
  const [diff, setDiff] = useState<GitDiffResponse | null>(null);
  const [diffLoading, setDiffLoading] = useState(false);
  const [diffError, setDiffError] = useState("");
  const [copiedDiff, setCopiedDiff] = useState(false);
  const [diffLineLimit, setDiffLineLimit] = useState(CODE_LINE_WINDOW);
  const [refreshTick, setRefreshTick] = useState(0);
  const [diffPollTick, setDiffPollTick] = useState(0);

  const statusReqIdRef = useRef(0);
  const diffReqIdRef = useRef(0);
  const statusInFlightRef = useRef(false);
  const copyTimerRef = useRef(0);
  const lastSelSigRef = useRef("");
  const requestedFocusRef = useRef<string | null>(null);

  useEffect(() => {
    return () => window.clearTimeout(copyTimerRef.current);
  }, []);

  useEffect(() => {
    statusReqIdRef.current += 1;
    diffReqIdRef.current += 1;
    setScope("wt");
    setStatus(null);
    setSelectedPath("");
    setMissingFocusPath("");
    setDiff(null);
    setDiffError("");
    lastSelSigRef.current = "";
    requestedFocusRef.current = null;
  }, [machine.id, cwd]);

  const normalizeRelFile = useCallback(
    (rawPath: string): string => {
      const cleaned = rawPath.replace(/\\/g, "/").trim();
      const rootNorm = cwd.replace(/\\/g, "/").replace(/\/+$/, "");
      if (rootNorm && cleaned.startsWith(`${rootNorm}/`)) {
        return cleaned.slice(rootNorm.length + 1);
      }
      return cleaned.replace(/^\/+/, "");
    },
    [cwd],
  );

  useEffect(() => {
    if (!initialFile) return;
    const rel = normalizeRelFile(initialFile);
    setScope("wt");
    requestedFocusRef.current = rel;
    setMissingFocusPath("");
    setSelectedPath(rel);
    setDiff(null);
    onClearInitialFile?.();
  }, [initialFile, normalizeRelFile, onClearInitialFile]);

  const loadStatus = useCallback(
    async (silent = false) => {
      if (!cwd || !machine.online) return;
      if (silent && statusInFlightRef.current) return;
      statusInFlightRef.current = true;
      const reqId = ++statusReqIdRef.current;
      if (!silent) setLoading(true);
      setError("");
      try {
        const res = await api.gitStatus(machine.id, cwd, scope);
        if (reqId !== statusReqIdRef.current) return;
        setStatus(res);
        setSelectedPath((prev) => {
          const wanted = requestedFocusRef.current;
          if (wanted) {
            requestedFocusRef.current = null;
            if (res.files.some((f) => f.path === wanted)) {
              setMissingFocusPath("");
              return wanted;
            }
            setMissingFocusPath(wanted);
            return wanted;
          }
          if (prev && res.files.some((f) => f.path === prev)) {
            setMissingFocusPath("");
            const hit = res.files.find((f) => f.path === prev);
            const sig = hit ? `${hit.status}:${hit.added ?? ""}:${hit.removed ?? ""}` : "";
            if (sig && lastSelSigRef.current && sig !== lastSelSigRef.current) {
              setDiffPollTick((n) => n + 1);
            }
            lastSelSigRef.current = sig;
            return prev;
          }
          if (prev && prev === missingFocusPath) return prev;
          setMissingFocusPath("");
          const nextPath = res.files[0]?.path ?? "";
          const firstHit = res.files[0];
          lastSelSigRef.current = firstHit ? `${firstHit.status}:${firstHit.added ?? ""}:${firstHit.removed ?? ""}` : "";
          return nextPath;
        });
      } catch (err) {
        if (reqId !== statusReqIdRef.current) return;
        if (!silent) setError(err instanceof Error ? err.message : String(err));
      } finally {
        statusInFlightRef.current = false;
        if (reqId === statusReqIdRef.current && !silent) setLoading(false);
      }
    },
    [api, machine.id, machine.online, cwd, scope, missingFocusPath],
  );

  useEffect(() => {
    if (!active) return;
    void loadStatus(false);
    const id = window.setInterval(() => void loadStatus(true), 4500);
    return () => window.clearInterval(id);
  }, [active, loadStatus, refreshTick]);

  useEffect(() => {
    const reqId = ++diffReqIdRef.current;
    window.clearTimeout(copyTimerRef.current);
    setCopiedDiff(false);
    setDiffLineLimit(CODE_LINE_WINDOW);
    // 切换文件或范围时立刻清空旧 Diff，避免「复制 Diff」误复制上一份补丁
    setDiff(null);
    setDiffError("");
    if (!active || !cwd || !machine.online || !selectedPath) {
      setDiffLoading(false);
      return;
    }
    setDiffLoading(true);
    const commit = scope.startsWith("commit:") ? scope.slice(7) : "";
    void api
      .gitDiff(machine.id, cwd, selectedPath, commit)
      .then((res) => {
        if (reqId !== diffReqIdRef.current) return;
        setDiff(res);
      })
      .catch((err) => {
        if (reqId !== diffReqIdRef.current) return;
        setDiffError(err instanceof Error ? err.message : String(err));
      })
      .finally(() => {
        if (reqId === diffReqIdRef.current) setDiffLoading(false);
      });
  }, [api, active, machine.id, machine.online, cwd, selectedPath, scope, refreshTick, diffPollTick]);

  const groupedFiles = useMemo(() => {
    const q = filter.trim().toLowerCase();
    const list = (status?.files ?? []).filter((f) => !q || f.path.toLowerCase().includes(q));
    const groups = new Map<string, GitChangedFile[]>();
    for (const f of list) {
      const idx = f.path.lastIndexOf("/");
      const dir = idx >= 0 ? f.path.slice(0, idx + 1) : "";
      groups.set(dir, [...(groups.get(dir) ?? []), f]);
    }
    return [...groups.entries()].sort(([a], [b]) => a.localeCompare(b));
  }, [status, filter]);

  const diffRows = useMemo(() => (diff?.patch ? parseUnifiedDiff(diff.patch) : []), [diff]);
  const shownDiffRows = useMemo(() => diffRows.slice(0, diffLineLimit), [diffRows, diffLineLimit]);
  const currentCommit = scope.startsWith("commit:") ? scope.slice(7) : "";

  if (!cwd) {
    return <p className="herdr-wb-state">当前会话未绑定工作目录。</p>;
  }
  if (!machine.online) {
    return <p className="herdr-wb-state is-error">机器「{machine.label}」离线，无法查询 Git 状态。</p>;
  }
  if (status && !status.is_git_repo) {
    return <p className="herdr-wb-state">当前目录不是 Git 仓库。</p>;
  }

  return (
    <div className="herdr-wb-git">
      <header className="herdr-wb-subbar">
        <div className="herdr-wb-subbar-left">
          <select
            className="herdr-wb-scope-select"
            aria-label="改动范围"
            value={scope}
            onChange={(ev) => {
              statusReqIdRef.current += 1;
              diffReqIdRef.current += 1;
              setScope(ev.target.value);
              setStatus(null);
              setSelectedPath("");
              setMissingFocusPath("");
              setDiff(null);
            }}
          >
            <option value="wt">未提交改动{status?.branch ? ` · ${status.branch}` : ""}</option>
            {(status?.commits ?? []).map((c) => (
              <option key={c.sha} value={`commit:${c.sha}`}>
                {c.short} {c.subject.slice(0, 42)} ({c.time})
              </option>
            ))}
          </select>
          {status ? (
            <span className="herdr-wb-git-totals">
              {status.truncated && status.total_files ? `前 ${status.files.length} / ${status.total_files} 个文件` : `${status.files.length} 个文件`}
              {status.total_added > 0 ? <em className="is-add">+{status.total_added}</em> : null}
              {status.total_removed > 0 ? <em className="is-del">−{status.total_removed}</em> : null}
            </span>
          ) : null}
        </div>
        <div className="herdr-wb-subbar-right">
          <button
            type="button"
            className="herdr-wb-icon-btn"
            title="刷新改动"
            aria-label="刷新改动"
            onClick={() => setRefreshTick((n) => n + 1)}
          >
            <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
              <path d="M21 12a9 9 0 1 1-2.6-6.4L21 8" />
              <path d="M21 3v5h-5" />
            </svg>
          </button>
        </div>
      </header>

      {error ? <p className="herdr-wb-state is-error">{error}</p> : null}

      <div className="herdr-wb-git-split">
        <nav className="herdr-wb-git-list" aria-label="变更文件列表">
          <div className="herdr-wb-filter-bar">
            <input
              type="search"
              value={filter}
              placeholder="筛选改动文件…"
              aria-label="筛选改动文件"
              onChange={(ev) => setFilter(ev.target.value)}
            />
          </div>
          {status?.truncated ? (
            <p className="herdr-wb-trunc-note">改动文件过多，已展示前 {status.files.length} 项</p>
          ) : null}
          {loading && !status ? (
            <p className="herdr-wb-state">读取改动中…</p>
          ) : groupedFiles.length === 0 ? (
            <p className="herdr-wb-state">{filter ? "没有匹配的文件" : "工作区干净，暂无改动"}</p>
          ) : (
            <div className="herdr-wb-git-groups">
              {groupedFiles.map(([dir, items]) => (
                <div key={dir || "root"} className="herdr-wb-git-group">
                  {dir ? <div className="herdr-wb-git-dir">{dir}</div> : null}
                  {items.map((f) => {
                    const activeRow = f.path === selectedPath;
                    const shortName = dir ? f.path.slice(dir.length) : f.path;
                    return (
                      <button
                        key={f.path}
                        type="button"
                        className={`herdr-wb-git-file${activeRow ? " is-active" : ""}`}
                        title={f.path}
                        onClick={() => {
                          setMissingFocusPath("");
                          setSelectedPath(f.path);
                        }}
                      >
                        <span className={`herdr-wb-git-badge is-${f.status.toLowerCase()}`}>{f.status}</span>
                        <span className="herdr-wb-git-name">{shortName}</span>
                        <span className="herdr-wb-git-counts">
                          {f.added === null ? (
                            <em>bin</em>
                          ) : (
                            <>
                              {f.added > 0 ? <em className="is-add">+{f.added}</em> : null}
                              {f.removed && f.removed > 0 ? <em className="is-del">−{f.removed}</em> : null}
                            </>
                          )}
                        </span>
                      </button>
                    );
                  })}
                </div>
              ))}
            </div>
          )}
        </nav>

        <section className="herdr-wb-git-diff" aria-label="文件差异详情">
          {!selectedPath ? (
            <p className="herdr-wb-state">选择一个变更文件查看差异</p>
          ) : (
            <>
              <div className="herdr-wb-diff-head">
                <code className="herdr-wb-diff-path" title={selectedPath}>
                  {selectedPath}
                </code>
                <div className="herdr-wb-subbar-right">
                  {diff?.truncated ? <span className="herdr-wb-meta-pill is-warn">已截断</span> : null}
                  <button
                    type="button"
                    className="herdr-wb-text-btn"
                    onClick={() => onOpenInFiles(selectedPath, currentCommit)}
                  >
                    {currentCommit ? "查看该提交版本" : "查看全文"}
                  </button>
                  {diff && diff.path === selectedPath && diff.patch ? (
                    <button
                      type="button"
                      className="herdr-wb-text-btn"
                      onClick={() => {
                        void copyText(diff.patch).then((ok) => {
                          if (!ok) return;
                          setCopiedDiff(true);
                          window.clearTimeout(copyTimerRef.current);
                          copyTimerRef.current = window.setTimeout(() => setCopiedDiff(false), 1500);
                        });
                      }}
                    >
                      {copiedDiff ? "已复制" : "复制 Diff"}
                    </button>
                  ) : null}
                </div>
              </div>
              {missingFocusPath && missingFocusPath === selectedPath ? (
                <p className="herdr-wb-trunc-note">
                  该对话改动文件当前不在工作区未提交列表中（可能已提交或已还原），以下尝试读取实时差异。
                </p>
              ) : null}
              <div className="herdr-wb-diff-scroll">
                {diffLoading ? (
                  <p className="herdr-wb-state">读取差异中…</p>
                ) : diffError ? (
                  <p className="herdr-wb-state is-error">{diffError}</p>
                ) : diff?.is_binary ? (
                  <p className="herdr-wb-state">二进制文件差异，不支持文本 Diff 展示</p>
                ) : diffRows.length === 0 ? (
                  <p className="herdr-wb-state">该文件当前无未提交文本差异</p>
                ) : (
                  <div className="herdr-wb-diff-table">
                    {shownDiffRows.map((row, idx) => (
                      <div key={idx} className={`herdr-wb-diff-row is-${row.kind}`}>
                        <span className="herdr-wb-diff-ln">{row.oldLine ?? ""}</span>
                        <span className="herdr-wb-diff-ln">{row.newLine ?? ""}</span>
                        <span className="herdr-wb-diff-code">{row.text}</span>
                      </div>
                    ))}
                    {diffRows.length > shownDiffRows.length ? (
                      <div className="herdr-wb-load-more">
                        <button
                          type="button"
                          className="herdr-wb-text-btn"
                          onClick={() => setDiffLineLimit((n) => n + CODE_LINE_WINDOW)}
                        >
                          显示更多差异行（当前 {shownDiffRows.length} / {diffRows.length}）
                        </button>
                      </div>
                    ) : null}
                  </div>
                )}
              </div>
            </>
          )}
        </section>
      </div>
    </div>
  );
}

/** 多机器实时终端标签（Herdr 屏幕镜像 + 独立辅助 Shell 窗格，按机器/窗格严格隔离输出与输入草稿）。 */
function TerminalTabPanel({
  api,
  machine,
  project,
  session,
  active,
  onFleetChanged,
}: {
  api: HerdrApi;
  machine: HerdrMachineMeta;
  project: HerdrProjectMeta;
  session: HerdrSessionMeta;
  active: boolean;
  onFleetChanged: () => void;
}) {
  const [targetPaneId, setTargetPaneId] = useState(session.pane_id);
  const [pendingShells, setPendingShells] = useState<{ pane_id: string; title: string }[]>([]);
  const [rawAnsi, setRawAnsi] = useState("");
  const [screenLoadedFor, setScreenLoadedFor] = useState("");
  const [wrap, setWrap] = useState(true);
  const [fontSize, setFontSize] = useState(12);
  const [draftsByPane, setDraftsByPane] = useState<Record<string, string>>({});
  const [sending, setSending] = useState(false);
  const [creating, setCreating] = useState(false);
  const [error, setError] = useState("");
  const [copied, setCopied] = useState(false);
  const lastRevRef = useRef(-1);
  const lastTextRef = useRef("");
  const copyTimerRef = useRef(0);
  const originRef = useRef({ machineId: machine.id, sessionPaneId: session.pane_id });
  const viewportRef = useRef<HTMLDivElement>(null);
  const stickBottomRef = useRef(true);

  useEffect(() => {
    originRef.current = { machineId: machine.id, sessionPaneId: session.pane_id };
  }, [machine.id, session.pane_id]);

  useEffect(() => {
    return () => window.clearTimeout(copyTimerRef.current);
  }, []);

  const shellPanes = useMemo(() => {
    const fromFleet = project.sessions
      .filter((s) => !s.archived && (!s.agent || s.pane_id === session.pane_id))
      .map((s) => ({ pane_id: s.pane_id, title: s.title, agent: s.agent }));
    const knownIds = new Set(fromFleet.map((s) => s.pane_id));
    const extras = pendingShells
      .filter((p) => !knownIds.has(p.pane_id))
      .map((p) => ({ pane_id: p.pane_id, title: p.title, agent: "" }));
    return [...fromFleet, ...extras];
  }, [project.sessions, session.pane_id, pendingShells]);

  // Fleet 快照纳入新建 Shell 后自动清理临时占位项
  useEffect(() => {
    const fleetIds = new Set(project.sessions.map((s) => s.pane_id));
    setPendingShells((prev) => {
      const next = prev.filter((p) => !fleetIds.has(p.pane_id));
      return next.length === prev.length ? prev : next;
    });
  }, [project.sessions]);

  useEffect(() => {
    setTargetPaneId(session.pane_id);
    setPendingShells([]);
    lastRevRef.current = -1;
    lastTextRef.current = "";
    setRawAnsi("");
    setScreenLoadedFor("");
    setError("");
  }, [machine.id, session.pane_id]);

  // 若选中的辅助终端被关闭（且不在刚刚新建的占位列表中），自动切回当前会话窗格
  useEffect(() => {
    if (targetPaneId !== session.pane_id && !shellPanes.some((s) => s.pane_id === targetPaneId)) {
      setTargetPaneId(session.pane_id);
    }
  }, [shellPanes, targetPaneId, session.pane_id]);

  const paneKey = `${machine.id}/${targetPaneId}`;
  const inputText = draftsByPane[paneKey] ?? "";
  const setCurrentDraft = (next: string) => {
    setDraftsByPane((prev) => ({ ...prev, [paneKey]: next }));
  };

  useEffect(() => {
    if (!active || !machine.online || !targetPaneId) return;
    let alive = true;
    let inFlight = false;
    const boundKey = `${machine.id}/${targetPaneId}`;
    lastRevRef.current = -1;
    lastTextRef.current = "";
    setRawAnsi("");
    setScreenLoadedFor("");
    setError("");
    const pull = () => {
      if (inFlight) return;
      inFlight = true;
      void api
        .screen(machine.id, targetPaneId, 200, "ansi")
        .then((res) => {
          if (!alive) return;
          const rev = res.revision ?? 0;
          const nextText = res.text || "";
          if (rev > 0 && rev === lastRevRef.current) {
            setScreenLoadedFor(boundKey);
            return;
          }
          if (rev <= 0 && lastRevRef.current === 0 && nextText === lastTextRef.current) {
            setScreenLoadedFor(boundKey);
            return;
          }
          lastRevRef.current = rev;
          lastTextRef.current = nextText;
          setRawAnsi(nextText);
          setScreenLoadedFor(boundKey);
          setError("");
        })
        .catch((err) => {
          if (alive) setError(err instanceof Error ? err.message : String(err));
        })
        .finally(() => {
          inFlight = false;
        });
    };
    pull();
    const id = window.setInterval(pull, 650);
    return () => {
      alive = false;
      window.clearInterval(id);
    };
  }, [api, active, machine.id, machine.online, targetPaneId]);

  const parsedLines = useMemo(() => parseAnsiLines(rawAnsi), [rawAnsi]);

  useEffect(() => {
    const el = viewportRef.current;
    if (!el || !stickBottomRef.current) return;
    el.scrollTop = el.scrollHeight;
  }, [parsedLines]);

  const sendKeys = async (keys: string[]) => {
    if (!machine.online || !targetPaneId) return;
    setSending(true);
    try {
      await api.sendKeys(machine.id, targetPaneId, keys);
      lastRevRef.current = -1;
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setSending(false);
    }
  };

  const handleSendInput = async () => {
    if (!machine.online || !targetPaneId || sending) return;
    const boundKey = paneKey;
    const boundPane = targetPaneId;
    const boundMachine = machine.id;
    const text = inputText;
    setSending(true);
    setDraftsByPane((prev) => ({ ...prev, [boundKey]: "" }));
    try {
      await api.sendTerminalInput(boundMachine, boundPane, text, true);
      lastRevRef.current = -1;
    } catch (err) {
      setDraftsByPane((prev) => ({ ...prev, [boundKey]: text }));
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setSending(false);
    }
  };

  const handleNewShell = async () => {
    if (!machine.online || creating) return;
    const origMachine = machine.id;
    const origSession = session.pane_id;
    setCreating(true);
    setError("");
    try {
      const count = shellPanes.filter((s) => !s.agent).length + 1;
      const title = `终端 ${count}`;
      const created = await api.createShellPane(origMachine, project.workspace_id, project.cwd, title);
      if (originRef.current.machineId !== origMachine || originRef.current.sessionPaneId !== origSession) {
        onFleetChanged();
        return;
      }
      // 立即登记新建窗格，避免 Fleet 异步刷新前被当成已关闭而跳回 Agent
      setPendingShells((prev) => [...prev, { pane_id: created.pane_id, title: created.title || title }]);
      setTargetPaneId(created.pane_id);
      lastRevRef.current = -1;
      onFleetChanged();
    } catch (err) {
      if (originRef.current.machineId === origMachine && originRef.current.sessionPaneId === origSession) {
        setError(err instanceof Error ? err.message : String(err));
      }
    } finally {
      setCreating(false);
    }
  };

  const handleCloseShell = async (paneId: string) => {
    if (paneId === session.pane_id) return;
    try {
      await api.closeSession(machine.id, paneId);
      setPendingShells((prev) => prev.filter((p) => p.pane_id !== paneId));
      setDraftsByPane((prev) => {
        const next = { ...prev };
        delete next[`${machine.id}/${paneId}`];
        return next;
      });
      if (targetPaneId === paneId) setTargetPaneId(session.pane_id);
      onFleetChanged();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  };

  const handleViewportKeyDown = (ev: ReactKeyboardEvent<HTMLDivElement>) => {
    if (sending) return;
    if (ev.ctrlKey && !ev.metaKey && !ev.altKey && ev.key.toLowerCase() === "c") {
      if (window.getSelection()?.toString()) return;
      ev.preventDefault();
      void sendKeys(["ctrl+c"]);
      return;
    }
    const keyMap: Record<string, string> = {
      Escape: "esc",
      ArrowUp: "up",
      ArrowDown: "down",
      Enter: "enter",
      Tab: ev.shiftKey ? "shift+tab" : "tab",
    };
    const mapped = keyMap[ev.key];
    if (mapped) {
      ev.preventDefault();
      void sendKeys([mapped]);
    }
  };

  if (!machine.online) {
    return <p className="herdr-wb-state is-error">机器「{machine.label}」离线，无法连接终端。</p>;
  }

  const isCurrentScreenReady = screenLoadedFor === paneKey;

  return (
    <div className="herdr-wb-term">
      <header className="herdr-wb-subbar herdr-wb-term-head">
        <div className="herdr-wb-term-panes" role="tablist" aria-label="工作区终端列表">
          {shellPanes.map((pane) => {
            const isMain = pane.pane_id === session.pane_id;
            const isSel = pane.pane_id === targetPaneId;
            return (
              <span key={pane.pane_id} className={`herdr-wb-term-chip${isSel ? " is-active" : ""}`}>
                <button
                  type="button"
                  role="tab"
                  aria-selected={isSel}
                  className="herdr-wb-term-chip-btn"
                  onClick={() => setTargetPaneId(pane.pane_id)}
                >
                  {isMain ? "Agent 屏幕镜像" : pane.title || "Shell"}
                </button>
                {!isMain ? (
                  <button
                    type="button"
                    className="herdr-wb-term-chip-x"
                    title="关闭此终端"
                    aria-label="关闭此终端"
                    onClick={() => void handleCloseShell(pane.pane_id)}
                  >
                    ×
                  </button>
                ) : null}
              </span>
            );
          })}
          <button
            type="button"
            className="herdr-wb-text-btn"
            disabled={creating}
            title={`在 ${machine.label} · ${project.label} 新建独立 Shell 终端`}
            onClick={() => void handleNewShell()}
          >
            {creating ? "创建中…" : "+ 新建终端"}
          </button>
        </div>

        <div className="herdr-wb-subbar-right">
          <button
            type="button"
            className={`herdr-wb-text-btn${wrap ? " is-active" : ""}`}
            title={wrap ? "当前：适应窗口换行" : "当前：原始宽度横滚"}
            onClick={() => setWrap((v) => !v)}
          >
            {wrap ? "换行" : "原宽"}
          </button>
          <button
            type="button"
            className="herdr-wb-icon-btn"
            title="缩小文字"
            aria-label="缩小文字"
            onClick={() => setFontSize((n) => Math.max(10, n - 1))}
          >
            A-
          </button>
          <button
            type="button"
            className="herdr-wb-icon-btn"
            title="放大文字"
            aria-label="放大文字"
            onClick={() => setFontSize((n) => Math.min(16, n + 1))}
          >
            A+
          </button>
          <button
            type="button"
            className="herdr-wb-text-btn"
            onClick={() => {
              const plain = parsedLines.map((ln) => ln.map((s) => s.text).join("")).join("\n");
              void copyText(plain).then((ok) => {
                if (!ok) return;
                setCopied(true);
                window.clearTimeout(copyTimerRef.current);
                copyTimerRef.current = window.setTimeout(() => setCopied(false), 1500);
              });
            }}
          >
            {copied ? "已复制" : "复制"}
          </button>
        </div>
      </header>

      {error ? <p className="herdr-wb-state is-error">{error}</p> : null}

      <div
        ref={viewportRef}
        tabIndex={0}
        className={`herdr-wb-term-viewport${wrap ? " is-wrap" : ""}`}
        style={{ fontSize: `${fontSize}px` }}
        aria-label="Herdr 终端屏幕镜像（聚焦后可用 Esc、Ctrl+C、Tab、方向键直接控制）"
        onKeyDown={handleViewportKeyDown}
        onScroll={(ev) => {
          const el = ev.currentTarget;
          stickBottomRef.current = el.scrollHeight - el.scrollTop - el.clientHeight < 36;
        }}
      >
        {!isCurrentScreenReady ? (
          <span className="herdr-wb-term-empty">正在读取窗格屏幕…</span>
        ) : parsedLines.length === 0 ? (
          <span className="herdr-wb-term-empty">（终端暂无输出）</span>
        ) : (
          parsedLines.map((segs, lineIdx) => (
            <div key={lineIdx} className="herdr-wb-term-line">
              {segs.length === 0
                ? "\u00a0"
                : segs.map((seg, segIdx) => (
                    <span
                      key={segIdx}
                      style={{
                        color: seg.fg,
                        backgroundColor: seg.bg,
                        fontWeight: seg.bold ? 600 : undefined,
                        opacity: seg.dim ? 0.65 : undefined,
                        fontStyle: seg.italic ? "italic" : undefined,
                        textDecoration: seg.underline ? "underline" : undefined,
                      }}
                    >
                      {seg.text}
                    </span>
                  ))}
            </div>
          ))
        )}
      </div>

      <footer className="herdr-wb-term-footer">
        <div className="herdr-wb-term-keys" role="toolbar" aria-label="快捷控制键">
          {[
            { label: "Esc", keys: ["esc"] },
            { label: "Ctrl+C", keys: ["ctrl+c"] },
            { label: "Tab", keys: ["tab"] },
            { label: "⇧Tab", keys: ["shift+tab"] },
            { label: "↑", keys: ["up"] },
            { label: "↓", keys: ["down"] },
            { label: "Enter", keys: ["enter"] },
          ].map((item) => (
            <button
              key={item.label}
              type="button"
              className="herdr-wb-key-btn"
              disabled={sending}
              onClick={() => void sendKeys(item.keys)}
            >
              {item.label}
            </button>
          ))}
        </div>
        <form
          className="herdr-wb-term-form"
          onSubmit={(ev) => {
            ev.preventDefault();
            void handleSendInput();
          }}
        >
          <input
            type="text"
            value={inputText}
            placeholder={
              targetPaneId === session.pane_id
                ? "Herdr 屏幕镜像 · 向当前 Agent 窗格发送单行输入并回车…"
                : "Herdr 辅助 Shell · 输入命令并回车（支持上方控制键）…"
            }
            aria-label="终端输入"
            disabled={sending || !isCurrentScreenReady}
            onChange={(ev) => setCurrentDraft(ev.target.value)}
          />
          <button type="submit" className="herdr-wb-term-send" disabled={sending || !isCurrentScreenReady}>
            发送
          </button>
        </form>
      </footer>
    </div>
  );
}

function DesignTabIcon() {
  return (
    <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.65" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <path d="M15.707 21.293a1 1 0 0 1-1.414 0l-1.586-1.586a1 1 0 0 1 0-1.414l5.586-5.586a1 1 0 0 1 1.414 0l1.586 1.586a1 1 0 0 1 0 1.414z" />
      <path d="m18 13-1.375-6.874a1 1 0 0 0-.746-.776L3.235 2.028a1 1 0 0 0-1.207 1.207L5.35 15.879a1 1 0 0 0 .776.746L13 18" />
      <path d="m2.3 2.3 7.286 7.286" />
      <circle cx="11" cy="11" r="2" />
    </svg>
  );
}

type DesignLiveEvent =
  | { type: "agent"; turn: string; document: string; view: "canvas" | "preview" }
  | { type: "changed"; document: string; revision: number }
  | { type: "resync" };

interface QueuedDesignEvent {
  readonly seq: number;
  readonly event: DesignLiveEvent;
}

/** 复用 Akashic Design 插件的同源画布 iframe（/design/assets/editor.html）与实时协同协议。 */
function DesignTabPanel({
  api,
  designSession,
  active,
  enabled,
  liveEvents,
}: {
  api: HerdrApi;
  designSession: string;
  active: boolean;
  enabled: boolean;
  liveEvents: readonly QueuedDesignEvent[];
}) {
  const hostRef = useRef<HTMLDivElement>(null);
  const frameRef = useRef<HTMLIFrameElement | null>(null);
  const readyRef = useRef(false);
  const queuedRef = useRef<Record<string, unknown>[]>([]);
  const lastSeqRef = useRef(0);
  const activeRef = useRef(active);
  activeRef.current = active;
  const sessionRef = useRef(designSession);
  sessionRef.current = designSession;
  const [started, setStarted] = useState(false);

  const postToFrame = useCallback((message: Record<string, unknown>, transfer: Transferable[] = [], targetFrame?: HTMLIFrameElement) => {
    const frame = targetFrame ?? frameRef.current;
    if (targetFrame && frameRef.current !== targetFrame) return;
    if (!readyRef.current) {
      if (frame && (message.type === "agent" || message.type === "changed")) {
        queuedRef.current.push(message);
      }
      return;
    }
    frame?.contentWindow?.postMessage({ channel: DESIGN_CHANNEL, ...message }, location.origin, transfer);
  }, []);

  useEffect(() => {
    if (enabled && active && !started) setStarted(true);
  }, [active, enabled, started]);

  // 首次可见才挂载编辑器 iframe，卸载时彻底释放；异步请求回包严格绑定到发起请求的 iframe 实例。
  useEffect(() => {
    const host = hostRef.current;
    if (!enabled || !started || !host) return;
    readyRef.current = false;

    const frame = document.createElement("iframe");
    frame.className = "herdr-design-frame";
    frame.title = "设计编辑器";
    frame.src = DESIGN_FRAME_URL;
    frameRef.current = frame;
    host.replaceChildren(frame);

    const onFrameMessage = (event: MessageEvent<Record<string, unknown>>) => {
      if (frameRef.current !== frame || event.source !== frame.contentWindow || event.origin !== location.origin) return;
      const data = event.data;
      if (!data || data.channel !== DESIGN_CHANNEL) return;
      if (data.type === "ready") {
        readyRef.current = true;
        postToFrame({
          type: "init",
          session: sessionRef.current,
          dark: currentTheme().colorScheme === "dark",
          active: activeRef.current,
        }, [], frame);
        const pending = queuedRef.current;
        queuedRef.current = [];
        for (const msg of pending) postToFrame(msg, [], frame);
      } else if (data.type === "request" && typeof data.id === "number" && typeof data.path === "string" && typeof data.method === "string") {
        const reqId = data.id;
        const headers = Array.isArray(data.headers) ? (data.headers as [string, string][]) : [];
        const body = data.body instanceof ArrayBuffer ? data.body : null;
        void api
          .designRequest(data.path, { method: data.method, headers, body })
          .then((reply) => postToFrame({ type: "response", id: reqId, ...reply }, [reply.body], frame))
          .catch((err) =>
            postToFrame({
              type: "response",
              id: reqId,
              error: err instanceof Error ? err.message : String(err),
            }, [], frame),
          );
      }
    };

    window.addEventListener("message", onFrameMessage);
    const stopTheme = subscribeTheme(() => {
      postToFrame({ type: "theme", dark: currentTheme().colorScheme === "dark" }, [], frame);
    });

    return () => {
      stopTheme();
      window.removeEventListener("message", onFrameMessage);
      readyRef.current = false;
      queuedRef.current = [];
      if (frameRef.current === frame) frameRef.current = null;
      host.replaceChildren();
    };
  }, [api, enabled, postToFrame, started]);

  useEffect(() => {
    if (!started) return;
    postToFrame({ type: "active", active });
  }, [active, postToFrame, started]);

  const lastAppliedSessionRef = useRef(designSession);
  useEffect(() => {
    if (!started) {
      lastAppliedSessionRef.current = designSession;
      return;
    }
    if (lastAppliedSessionRef.current === designSession) return;
    lastAppliedSessionRef.current = designSession;
    queuedRef.current = [];
    postToFrame({ type: "session", session: designSession });
  }, [designSession, postToFrame, started]);

  useEffect(() => {
    const fresh = liveEvents.filter((item) => item.seq > lastSeqRef.current);
    if (!fresh.length) return;
    lastSeqRef.current = fresh[fresh.length - 1].seq;
    for (const item of fresh) {
      const msg = item.event;
      if (msg.type === "agent") {
        if (!started) {
          queuedRef.current.push({ type: "agent", document: msg.document, view: msg.view });
          setStarted(true);
        } else {
          postToFrame({ type: "agent", document: msg.document, view: msg.view });
        }
      } else if (started) {
        postToFrame(msg as unknown as Record<string, unknown>);
      }
    }
  }, [liveEvents, postToFrame, started]);

  if (!enabled) {
    return (
      <div className="herdr-design-empty">
        <p className="herdr-wb-state">Design 插件未启用，启用后可在此与本机/远端 Agent 协同编辑设计画布与网页原型。</p>
      </div>
    );
  }

  return <div ref={hostRef} className="herdr-design-panel" />;
}

export interface HerdrWorkbenchProps {
  api: HerdrApi;
  workspaceRef: RefObject<HTMLDivElement | null>;
  machine: HerdrMachineMeta;
  project: HerdrProjectMeta;
  session: HerdrSessionMeta;
  layout: WorkbenchLayout;
  onChangeLayout: (next: WorkbenchLayout) => void;
  visualsEnabled?: boolean;
  designEnabled?: boolean;
  onRevealDesign?: (turnKey: string) => void;
  focusFile?: string | null;
  focusDiffFile?: string | null;
  onClearFocusFile?: () => void;
  onClearFocusDiffFile?: () => void;
  onOpenImage: (url: string, revokeOnClose?: boolean) => void;
  onFleetChanged: () => void;
  onSendRef?: (refText: string) => void;
  onNarrowChange?: (narrow: boolean) => void;
}

export function HerdrWorkbench({
  api,
  workspaceRef,
  machine,
  project,
  session,
  layout,
  onChangeLayout,
  visualsEnabled = true,
  designEnabled = true,
  onRevealDesign,
  focusFile,
  focusDiffFile,
  onClearFocusFile,
  onClearFocusDiffFile,
  onOpenImage,
  onFleetChanged,
  onSendRef,
  onNarrowChange,
}: HerdrWorkbenchProps) {
  const panelRef = useRef<HTMLElement>(null);
  const splitterRef = useRef<HTMLDivElement>(null);
  const dividerRef = useRef<HTMLDivElement>(null);
  const [panelWidthPx, setPanelWidthPx] = useState(520);
  const [upperRatio, setUpperRatio] = useState(50);
  const [dividing, setDividing] = useState(false);
  const [dragTab, setDragTab] = useState<{ fromGroup: 0 | 1; tabId: WorkbenchTabId } | null>(null);
  const [dropHint, setDropHint] = useState<{ group: 0 | 1; tabId: WorkbenchTabId; after: boolean } | null>(null);

  // 优先使用稳定的项目工作区根，避免前台进程切换目录导致工作台根漂移
  const cwd = project.cwd || session.cwd;

  // 复用 共享 人体工学分隔条：磁吸势阱 + Apple 橡皮筋 + 甩手弹簧收起，共享工作台宽度偏好
  const { useWorkbenchSplitter } = useSpaceFactories();
  const splitter = useWorkbenchSplitter({
    workspaceRef,
    panelRef,
    splitterRef,
    cssVarName: "--herdr-tools-width",
    minPanelPx: MIN_PANEL_WIDTH,
    minChatPx: MIN_CHAT_WIDTH,
    defaultRatio: DEFAULT_WIDTH_RATIO,
    disabled: layout.maximized,
    onCollapse: () => onChangeLayout({ ...layout, open: false, maximized: false }),
  });

  // 按实际宿主宽度与 ≤68rem 视口断点同步计算覆层态，确保 CSS 覆层与审批快捷键禁用条件完全一致
  useEffect(() => {
    const host = workspaceRef.current;
    if (!host) return;
    const mql = window.matchMedia("(max-width: 68rem)");
    const syncHostWidth = () => {
      const hostW = host.getBoundingClientRect().width;
      if (!Number.isFinite(hostW) || hostW <= 0) return;
      const narrow = mql.matches || hostW < MIN_CHAT_WIDTH + MIN_PANEL_WIDTH + 1;
      host.classList.toggle("is-tools-narrow", narrow);
      onNarrowChange?.(narrow);
      if (!narrow) {
        splitter.applyInitialWidth(host);
      }
    };
    syncHostWidth();
    const ro = new ResizeObserver(syncHostWidth);
    ro.observe(host);
    mql.addEventListener("change", syncHostWidth);
    return () => {
      ro.disconnect();
      mql.removeEventListener("change", syncHostWidth);
      host.classList.remove("is-tools-narrow");
    };
  }, [workspaceRef, onNarrowChange, splitter.applyInitialWidth]);

  // 观测面板实际宽度决定文件视图双栏/单栏
  useEffect(() => {
    const el = panelRef.current;
    if (!el || !layout.open) return;
    const ro = new ResizeObserver((entries) => {
      const w = entries[0]?.contentRect.width;
      if (w && Number.isFinite(w)) setPanelWidthPx(w);
    });
    ro.observe(el);
    return () => ro.disconnect();
  }, [layout.open]);

  // Esc 在铺满态时还原分栏（与 Akashic conversation_ui 一致）
  useEffect(() => {
    if (!layout.open) return;
    const onKey = (ev: KeyboardEvent) => {
      if (ev.key !== "Escape" || ev.defaultPrevented) return;
      if (layout.maximized) {
        ev.preventDefault();
        onChangeLayout({ ...layout, maximized: false });
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [layout, onChangeLayout]);

  const pinFileTab = useCallback(
    (relPath: string) => {
      onChangeLayout(openWorkbenchFile(layout, relPath));
    },
    [layout, onChangeLayout],
  );

  const openFileFromGit = useCallback(
    (relPath: string, commit = "") => {
      pinFileTab(commit ? `${relPath}@${commit}` : relPath);
    },
    [pinFileTab],
  );

  const designSession = useMemo(
    () => herdrDesignSessionId(machine.id, session.pane_id),
    [machine.id, session.pane_id],
  );
  const [designLiveEvents, setDesignLiveEvents] = useState<QueuedDesignEvent[]>([]);
  const designSeqRef = useRef(0);
  const revealDesignRef = useRef(onRevealDesign);
  useEffect(() => {
    revealDesignRef.current = onRevealDesign;
  }, [onRevealDesign]);

  // 工作台收起时同样保持轻量 Design live WS 连接：有序排队事件，Agent 一调用 design_* 立即展开右侧「设计」标签。
  useEffect(() => {
    if (!designEnabled || !designSession) return;
    let disposed = false;
    let ws: WebSocket | null = null;
    let retryTimer = 0;

    const pushEvent = (event: DesignLiveEvent) => {
      designSeqRef.current += 1;
      const entry: QueuedDesignEvent = { seq: designSeqRef.current, event };
      setDesignLiveEvents((prev) => [...prev.slice(-31), entry]);
    };

    const connect = () => {
      if (disposed) return;
      try {
        ws = new WebSocket(api.designLiveWsUrl(designSession));
      } catch {
        return;
      }
      const cur = ws;
      cur.addEventListener("open", () => {
        if (disposed || ws !== cur) return;
        pushEvent({ type: "resync" });
      });
      cur.addEventListener("message", (event) => {
        if (disposed || ws !== cur) return;
        try {
          const msg = JSON.parse(String(event.data)) as DesignLiveEvent;
          if (msg.type === "agent") {
            revealDesignRef.current?.(`design:${msg.turn}`);
          }
          pushEvent(msg);
        } catch {
          // 忽略坏消息
        }
      });
      cur.addEventListener("close", () => {
        if (disposed || ws !== cur) return;
        ws = null;
        retryTimer = window.setTimeout(connect, DESIGN_RETRY_MS);
      });
    };

    connect();
    return () => {
      disposed = true;
      window.clearTimeout(retryTimer);
      ws?.close();
      ws = null;
    };
  }, [api, designEnabled, designSession]);

  const handlePublishToDesign = useCallback(
    async (relPath: string, title?: string) => {
      await api.publishHtmlToDesign(machine.id, session.pane_id, cwd, relPath, title);
      onChangeLayout(openWorkbenchTool(layout, "design"));
    },
    [api, cwd, layout, machine.id, onChangeLayout, session.pane_id],
  );

  // 上下分屏水平分隔条（20%–80% 拖动与双击复位 50%，对齐 Akashic connectDivider）
  const onDividerPointerDown = (ev: ReactPointerEvent<HTMLDivElement>) => {
    if (!ev.isPrimary || ev.button !== 0) return;
    const panel = panelRef.current;
    const divider = dividerRef.current;
    if (!panel || !divider) return;
    ev.preventDefault();
    try { divider.setPointerCapture(ev.pointerId); } catch { /* ignore */ }
    setDividing(true);
    const pid = ev.pointerId;
    const onMove = (mEv: PointerEvent) => {
      if (mEv.pointerId !== pid) return;
      const box = panel.getBoundingClientRect();
      if (box.height <= 0) return;
      const pct = Math.min(80, Math.max(20, ((mEv.clientY - box.top) / box.height) * 100));
      setUpperRatio(pct);
    };
    const onUp = (uEv: PointerEvent) => {
      if (uEv.pointerId !== pid) return;
      window.removeEventListener("pointermove", onMove);
      window.removeEventListener("pointerup", onUp);
      window.removeEventListener("pointercancel", onUp);
      if (divider.hasPointerCapture(pid)) divider.releasePointerCapture(pid);
      setDividing(false);
    };
    window.addEventListener("pointermove", onMove);
    window.addEventListener("pointerup", onUp);
    window.addEventListener("pointercancel", onUp);
  };

  if (!layout.open) return null;

  const wide = panelWidthPx >= 640;
  const split = layout.groups.length > 1;
  const allOpenTabs = layout.groups.flatMap((g) => g.tabs);
  const terminalCount = allOpenTabs.filter(isTerminalTabId).length;

  const describeTab = (tabId: WorkbenchTabId): { label: string; title: string; icon: ReactNode } => {
    if (tabId === "launch") {
      return {
        label: "新标签页",
        title: "新标签页",
        icon: (
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" aria-hidden="true">
            <path d="M12 5v14M5 12h14" />
          </svg>
        ),
      };
    }
    if (tabId === "files") return { label: "文件", title: "工作区文件", icon: <FilesTabIcon /> };
    if (tabId === "git") return { label: "改动", title: "Git 改动", icon: <GitTabIcon /> };
    if (tabId === "design") return { label: "设计", title: "设计画布", icon: <DesignTabIcon /> };
    if (isTerminalTabId(tabId)) {
      const suffix = tabId === "terminal" ? "" : ` ${tabId.slice("terminal:".length)}`;
      return { label: `终端${suffix}`, title: `交互式终端${suffix}`, icon: <TerminalTabIcon /> };
    }
    const spec = tabId.slice(5);
    const parsed = parseFileTabSpec(spec);
    const base = basename(parsed.relPath);
    return {
      label: parsed.commit ? `${base}@${parsed.commit.slice(0, 7)}` : base,
      title: parsed.commit ? `${parsed.relPath} @ ${parsed.commit}` : parsed.relPath,
      icon: <FileDocIcon name={base} />,
    };
  };

  const launchTools: { id: CoreWorkbenchTabId; label: string; state: string; icon: ReactNode; disabled?: boolean }[] = [
    {
      id: "files",
      label: "文件",
      state: allOpenTabs.includes("files") ? "已打开 · 点击切过去" : "浏览本机 / SSH 工作区文件与 HTML 预览",
      icon: <FilesTabIcon />,
    },
    {
      id: "git",
      label: "改动",
      state: allOpenTabs.includes("git") ? "已打开 · 点击切过去" : "查看当前工作区 Git 状态与代码 Diff",
      icon: <GitTabIcon />,
    },
    {
      id: "terminal",
      label: "终端",
      state: terminalCount > 0 ? `已开 ${terminalCount} 个 · 点击新建独立终端` : "交互式 ANSI Shell（支持多开）",
      icon: <TerminalTabIcon />,
    },
    {
      id: "design",
      label: "设计",
      state: !designEnabled
        ? "未启用设计插件"
        : allOpenTabs.includes("design")
          ? "已打开 · 点击切过去"
          : "open-pencil 设计画布与网页原型预览",
      icon: <DesignTabIcon />,
      disabled: !designEnabled,
    },
  ];

  const renderPanelContent = (tabId: WorkbenchTabId, active: boolean, groupIdx: 0 | 1) => {
    if (tabId === "launch") {
      return (
        <div className="herdr-tools-launch">
          <h2 className="herdr-tools-launch-heading">工具</h2>
          <div className="herdr-tools-launch-tools">
            {launchTools.map((tool) => (
              <button
                key={tool.id}
                type="button"
                className="herdr-tools-launch-tool"
                aria-disabled={tool.disabled || undefined}
                onClick={() => {
                  if (tool.disabled) return;
                  onChangeLayout(
                    openWorkbenchTool(layout, tool.id, {
                      groupIndex: groupIdx,
                      replaceLaunch: true,
                      newInstance: tool.id === "terminal",
                    }),
                  );
                }}
              >
                {tool.icon}
                <span className="herdr-tools-launch-name">{tool.label}</span>
                <span className="herdr-tools-launch-state">{tool.state}</span>
              </button>
            ))}
          </div>
        </div>
      );
    }
    if (tabId === "files") {
      return (
        <FilesTabPanel
          api={api}
          machine={machine}
          cwd={cwd}
          wide={wide}
          visualsEnabled={visualsEnabled}
          designEnabled={designEnabled}
          onPublishToDesign={handlePublishToDesign}
          initialFile={focusFile}
          onClearInitialFile={onClearFocusFile}
          onPinFileTab={pinFileTab}
          onOpenImage={onOpenImage}
          onSendRef={onSendRef}
        />
      );
    }
    if (tabId === "git") {
      return (
        <GitTabPanel
          api={api}
          machine={machine}
          cwd={cwd}
          active={active}
          initialFile={focusDiffFile}
          onClearInitialFile={onClearFocusDiffFile}
          onOpenInFiles={openFileFromGit}
        />
      );
    }
    if (isTerminalTabId(tabId)) {
      return (
        <TerminalTabPanel
          api={api}
          machine={machine}
          project={project}
          session={session}
          active={active}
          onFleetChanged={onFleetChanged}
        />
      );
    }
    if (tabId === "design") {
      return (
        <DesignTabPanel
          api={api}
          designSession={designSession}
          active={active}
          enabled={designEnabled}
          liveEvents={designLiveEvents}
        />
      );
    }
    const spec = tabId.slice(5);
    const parsed = parseFileTabSpec(spec);
    return (
      <WorkspaceFileView
        api={api}
        machineId={machine.id}
        cwd={cwd}
        relPath={parsed.relPath}
        commit={parsed.commit}
        visualsEnabled={visualsEnabled}
        designEnabled={designEnabled}
        onPublishToDesign={handlePublishToDesign}
        onOpenImage={onOpenImage}
        onSendRef={onSendRef}
      />
    );
  };

  return (
    <>
      <div
        ref={splitterRef}
        className="herdr-tools-splitter"
        role="separator"
        aria-orientation="vertical"
        aria-label="调整工作台宽度"
        tabIndex={0}
        onPointerDown={splitter.onPointerDown}
        onDoubleClick={splitter.onDoubleClick}
        onKeyDown={splitter.onKeyDown}
      />

      <aside
        ref={panelRef}
        className={`herdr-tools${split ? " is-split" : ""}${dividing ? " is-dividing" : ""}`}
        style={split ? ({ "--herdr-tools-upper": `${upperRatio}%` } as CSSProperties) : undefined}
        aria-label="多机器工作台"
      >
        {layout.groups.map((group, rawIdx) => {
          const groupIdx = (rawIdx === 1 ? 1 : 0) as 0 | 1;
          const isFocused = split && layout.focus === groupIdx;
          return (
            <div
              key={`grp-${groupIdx}`}
              className={`herdr-tools-group${isFocused ? " is-focused" : ""}`}
              onPointerDown={() => {
                if (split && layout.focus !== groupIdx) onChangeLayout({ ...layout, focus: groupIdx });
              }}
            >
              <header className="herdr-tools-bar">
                <div
                  className="herdr-tools-tabs"
                  role="tablist"
                  aria-label={groupIdx === 0 ? "工作台标签" : "下方工作台标签"}
                  onDragOver={(ev) => {
                    if (!dragTab) return;
                    ev.preventDefault();
                    ev.dataTransfer.dropEffect = "move";
                  }}
                  onDrop={(ev) => {
                    if (!dragTab) return;
                    ev.preventDefault();
                    if (dropHint && dropHint.group === groupIdx) {
                      const idx = group.tabs.indexOf(dropHint.tabId);
                      const beforeId = dropHint.after ? (group.tabs[idx + 1] ?? null) : dropHint.tabId;
                      onChangeLayout(moveWorkbenchTab(layout, dragTab.fromGroup, dragTab.tabId, groupIdx, beforeId));
                    } else {
                      onChangeLayout(moveWorkbenchTab(layout, dragTab.fromGroup, dragTab.tabId, groupIdx, null));
                    }
                    setDragTab(null);
                    setDropHint(null);
                  }}
                >
                  {group.tabs.map((tabId) => {
                    const isActive = group.activeTab === tabId;
                    const meta = describeTab(tabId);
                    const isDrop = dropHint?.group === groupIdx && dropHint.tabId === tabId;
                    return (
                      <div
                        key={tabId}
                        draggable
                        className={`herdr-tools-tab-item${isActive ? " is-active" : ""}${isDrop ? " is-drop-target" : ""}${isDrop && dropHint?.after ? " is-drop-after" : ""}`}
                        onDragStart={(ev) => {
                          setDragTab({ fromGroup: groupIdx, tabId });
                          ev.dataTransfer.effectAllowed = "move";
                          ev.dataTransfer.setData("text/plain", tabId);
                        }}
                        onDragEnd={() => {
                          setDragTab(null);
                          setDropHint(null);
                        }}
                        onDragOver={(ev) => {
                          if (!dragTab || (dragTab.fromGroup === groupIdx && dragTab.tabId === tabId)) return;
                          ev.preventDefault();
                          ev.stopPropagation();
                          const rect = ev.currentTarget.getBoundingClientRect();
                          const after = ev.clientX >= rect.left + rect.width / 2;
                          setDropHint((prev) =>
                            prev && prev.group === groupIdx && prev.tabId === tabId && prev.after === after
                              ? prev
                              : { group: groupIdx, tabId, after },
                          );
                        }}
                        onAuxClick={(ev) => {
                          if (ev.button === 1) {
                            ev.preventDefault();
                            onChangeLayout(closeWorkbenchTab(layout, groupIdx, tabId));
                          }
                        }}
                      >
                        <button
                          type="button"
                          role="tab"
                          aria-selected={isActive}
                          className="herdr-tools-tab"
                          title={meta.title}
                          onClick={() => {
                            const nextGroups = layout.groups.map((g, gi) =>
                              gi === groupIdx ? { ...g, activeTab: tabId } : g,
                            );
                            onChangeLayout({ ...layout, focus: groupIdx, groups: nextGroups });
                          }}
                        >
                          {meta.icon}
                          <span className="herdr-tools-tab-label">{meta.label}</span>
                        </button>
                        <button
                          type="button"
                          className="herdr-tools-tab-close"
                          tabIndex={-1}
                          title={`关闭 ${meta.label}`}
                          aria-label={`关闭 ${meta.label}`}
                          onClick={(ev) => {
                            ev.stopPropagation();
                            onChangeLayout(closeWorkbenchTab(layout, groupIdx, tabId));
                          }}
                        >
                          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" aria-hidden="true">
                            <path d="M18 6 6 18M6 6l12 12" />
                          </svg>
                        </button>
                      </div>
                    );
                  })}
                </div>

                <button
                  type="button"
                  className="herdr-tools-button herdr-tools-new"
                  title="新标签页"
                  aria-label="新标签页"
                  onClick={() => onChangeLayout(openWorkbenchLaunch(layout, groupIdx))}
                >
                  <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.75" strokeLinecap="round" aria-hidden="true">
                    <path d="M12 5v14M5 12h14" />
                  </svg>
                </button>

                {groupIdx === 0 ? (
                  <div className="herdr-tools-end">
                    <button
                      type="button"
                      className="herdr-tools-button"
                      title={split ? "取消上下分屏" : "上下分屏"}
                      aria-label={split ? "取消上下分屏" : "上下分屏"}
                      aria-pressed={split}
                      onClick={() => onChangeLayout(toggleWorkbenchSplit(layout))}
                    >
                      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.65" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
                        <rect x="3" y="4" width="18" height="16" rx="2" />
                        <path d="M3 12h18" />
                      </svg>
                    </button>
                    <button
                      type="button"
                      className="herdr-tools-button herdr-tools-maximize"
                      title={layout.maximized ? "还原分栏 (Esc)" : "铺满工作台"}
                      aria-label={layout.maximized ? "还原分栏" : "铺满工作台"}
                      aria-pressed={layout.maximized}
                      onClick={() => onChangeLayout({ ...layout, maximized: !layout.maximized })}
                    >
                      {layout.maximized ? (
                        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.65" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
                          <path d="M14 10h6M14 10V4M10 14H4M10 14v6M14 10l6-6M10 14l-6 6" />
                        </svg>
                      ) : (
                        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.65" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
                          <path d="M15 4h5v5M9 20H4v-5M20 4l-6 6M4 20l6-6" />
                        </svg>
                      )}
                    </button>
                    <button
                      type="button"
                      className="herdr-tools-button"
                      title="收起工作台"
                      aria-label="收起工作台"
                      onClick={() => onChangeLayout({ ...layout, open: false, maximized: false })}
                    >
                      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.75" strokeLinecap="round" aria-hidden="true">
                        <path d="M18 6 6 18M6 6l12 12" />
                      </svg>
                    </button>
                  </div>
                ) : null}
              </header>

              <div className="herdr-tools-content">
                {group.tabs.map((tabId) => {
                  const active = layout.open && group.activeTab === tabId;
                  return (
                    <div key={`${groupIdx}:${tabId}`} className="herdr-tool-panel" hidden={!active}>
                      {renderPanelContent(tabId, active, groupIdx)}
                    </div>
                  );
                })}
              </div>

              {split && groupIdx === 0 ? (
                <div
                  ref={dividerRef}
                  className="herdr-tools-divider"
                  role="separator"
                  aria-orientation="horizontal"
                  aria-label="调整上下分屏高度"
                  aria-valuenow={Math.round(upperRatio)}
                  tabIndex={0}
                  title="拖动调整上下高度，双击恢复一半"
                  onPointerDown={onDividerPointerDown}
                  onDoubleClick={() => setUpperRatio(50)}
                  onKeyDown={(ev) => {
                    if (ev.key === "ArrowUp") {
                      ev.preventDefault();
                      setUpperRatio((v) => Math.max(20, v - 5));
                    } else if (ev.key === "ArrowDown") {
                      ev.preventDefault();
                      setUpperRatio((v) => Math.min(80, v + 5));
                    }
                  }}
                />
              ) : null}
            </div>
          );
        })}
      </aside>
    </>
  );
}

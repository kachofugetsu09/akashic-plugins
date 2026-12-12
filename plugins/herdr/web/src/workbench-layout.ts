export type CoreWorkbenchTabId = "files" | "git" | "terminal" | "design";
export type WorkbenchTabId = "launch" | CoreWorkbenchTabId | `terminal:${string}` | `file:${string}`;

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

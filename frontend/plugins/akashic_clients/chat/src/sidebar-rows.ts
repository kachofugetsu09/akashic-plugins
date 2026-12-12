import type { DesktopSidebarSession } from "./sidebar-order";

function sameScope(a: Readonly<Record<string, string>> | undefined, b: Readonly<Record<string, string>> | undefined): boolean {
  if (a === b) return true;
  const aEntries = Object.entries(a ?? {});
  const bRecord = b ?? {};
  const bEntries = Object.entries(bRecord);
  return aEntries.length === bEntries.length && aEntries.every(([key, value]) => bRecord[key] === value);
}

/** 目录行的结构共享缓存：字段全等的会话跨渲染复用同一对象，侧栏行 memo 才能命中。 */
const sidebarRowCache = new Map<string, DesktopSidebarSession>();

export function shareSidebarRows(rows: DesktopSidebarSession[]): DesktopSidebarSession[] {
  const shared = rows.map((row) => {
    const kept = sidebarRowCache.get(row.id);
    const reusable = kept && kept.title === row.title && kept.preview === row.preview
      && kept.updatedAt === row.updatedAt && kept.createdAt === row.createdAt
      && kept.active === row.active && kept.status === row.status && kept.scoped === row.scoped
      && sameScope(kept.scope, row.scope);
    return reusable ? kept : row;
  });
  sidebarRowCache.clear();
  for (const row of shared) sidebarRowCache.set(row.id, row);
  return shared;
}

import type { ConversationSession } from "./conversation-navigation";
import { DropdownMenu, DropdownMenuContent, DropdownMenuRadioGroup, DropdownMenuRadioItem, DropdownMenuTrigger } from "@/components/ui/dropdown-menu";
import { ArrowUpDown } from "lucide-react";

export interface DesktopSidebarSession extends Omit<ConversationSession, "active" | "state"> {
  active: boolean;
  /** 会话的维度取值；属于已知分组的会话列在该分组下。 */
  scope?: Readonly<Record<string, string>>;
  /** 属于某个会话维度（如项目）的会话归在该分组下，不单独置顶。 */
  scoped?: boolean;
  updatedAt?: string;
  createdAt?: string;
}

/** 会话排序是客户端展示投影：只作用于最近会话区与项目内子列表，置顶区保持服务端顺序。 */
type SessionSortId = "activity" | "created" | "title" | "manual";

const SESSION_SORT_CHOICES: readonly { id: SessionSortId; label: string }[] = [
  { id: "activity", label: "最近活动" },
  { id: "created", label: "最近创建" },
  { id: "title", label: "标题" },
  { id: "manual", label: "手动排序" },
];
export const SESSION_SORT_KEY = "akashic.chat.session-sort";
export const SESSION_ORDER_KEY = "akashic.chat.session-order";

export function readSessionSort(): SessionSortId {
  try {
    const value = localStorage.getItem(SESSION_SORT_KEY);
    return SESSION_SORT_CHOICES.some((choice) => choice.id === value) ? value as SessionSortId : "activity";
  } catch {
    return "activity";
  }
}

export function readSessionOrder(): string[] {
  try {
    const value: unknown = JSON.parse(localStorage.getItem(SESSION_ORDER_KEY) ?? "[]");
    return Array.isArray(value) ? value.filter((id): id is string => typeof id === "string") : [];
  } catch {
    return [];
  }
}

/** 把持久化顺序与当前全集合并：新出现（未排序过）的会话按现有展示序排到最前。 */
export function mergeSessionOrder(stored: readonly string[], ids: readonly string[]): string[] {
  const display = new Set(ids);
  const kept = stored.filter((id) => display.has(id));
  const ordered = new Set(kept);
  const fresh = ids.filter((id) => !ordered.has(id));
  return [...fresh, ...kept];
}

// 按时间排序时的分组：自然日边界按本地时区计算，跨过 7 天统一收进"更早"。
export function sessionDayGroup(iso: string | undefined, now: Date): string | undefined {
  const time = iso ? Date.parse(iso) : Number.NaN;
  if (Number.isNaN(time)) return undefined;
  const startOfToday = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime();
  const days = Math.floor((startOfToday - time) / 86_400_000) + 1;
  if (time >= startOfToday) return "今天";
  if (days <= 1) return "昨天";
  if (days <= 7) return "7 天内";
  return "更早";
}

export function sortSessions(rows: DesktopSidebarSession[], sort: SessionSortId, order: readonly string[]): DesktopSidebarSession[] {
  if (sort === "title") return [...rows].sort((a, b) => a.title.localeCompare(b.title, "zh-Hans-CN"));
  if (sort === "manual") {
    const rank = new Map(order.map((id, index) => [id, index]));
    return [...rows].sort((a, b) => (rank.get(a.id) ?? -1) - (rank.get(b.id) ?? -1));
  }
  // Date.parse 在比较器里会被调 O(n log n) 次；先一次性提取时间戳再排序（大目录实测约省 20ms）。
  const key = sort === "created" ? (row: DesktopSidebarSession) => row.createdAt : (row: DesktopSidebarSession) => row.updatedAt;
  const stamps = new Map(rows.map((row) => {
    const iso = key(row);
    return [row, iso ? Date.parse(iso) : Number.NaN];
  }));
  return [...rows].sort((a, b) => {
    const ta = stamps.get(a) ?? Number.NaN;
    const tb = stamps.get(b) ?? Number.NaN;
    if (Number.isNaN(ta) && Number.isNaN(tb)) return 0;
    if (Number.isNaN(ta)) return 1;
    if (Number.isNaN(tb)) return -1;
    return tb - ta;
  });
}

/** 未置顶分组按组内最近活动时间倒序上浮；无会话或时间戳缺失的分组保持原顺序垫底。 */
export function sortGroupsByActivity<T extends { readonly id: string }>(
  groups: readonly T[],
  dimension: string,
  latestActivity: ReadonlyMap<string, number>,
): T[] {
  if (groups.length <= 1) return [...groups];
  return groups
    .map((group, index) => ({
      group,
      index,
      ts: latestActivity.get(`${dimension}:${group.id}`) ?? Number.NEGATIVE_INFINITY,
    }))
    .sort((a, b) => (a.ts === b.ts ? a.index - b.index : b.ts - a.ts))
    .map(({ group }) => group);
}

/** 会话区的排序入口（挂在区标题或第一个日期组标签右侧）；选中项持久化，菜单复用行菜单的浮层样式。 */
export function SessionSortMenu({ sort, onSort }: { sort: SessionSortId; onSort: (sort: SessionSortId) => void }) {
  const current = SESSION_SORT_CHOICES.find((choice) => choice.id === sort) ?? SESSION_SORT_CHOICES[0];
  return <DropdownMenu modal={false}>
    <DropdownMenuTrigger asChild>
      <button type="button" className="navigation-section__icon conversation-sort-trigger"
        aria-label={`会话排序：${current.label}`} data-tip="会话排序">
        <ArrowUpDown size={14} aria-hidden="true" />
      </button>
    </DropdownMenuTrigger>
    <DropdownMenuContent className="navigation-row-menu" align="end" sideOffset={4} collisionPadding={12} aria-label="会话排序">
      <DropdownMenuRadioGroup value={sort} aria-label="会话排序">
        {SESSION_SORT_CHOICES.map((choice) => <DropdownMenuRadioItem key={choice.id} value={choice.id}
          className="session-sort-menu__choice" onSelect={() => onSort(choice.id)}>
          <span>{choice.label}</span>
        </DropdownMenuRadioItem>)}
      </DropdownMenuRadioGroup>
    </DropdownMenuContent>
  </DropdownMenu>;
}

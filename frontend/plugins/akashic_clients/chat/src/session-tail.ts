import type { TimelineMessage } from "./message-timeline";
import { chatHistoryPage, readTailSnapshot } from "./web-chat-data";

/** 回访会话时先展示的尾页快照；只做展示缓存，事实仍以服务端分页与实时帧为准。 */
export interface SessionTail {
  items: TimelineMessage[];
  throughSeq: number;
  beforeSeq: number | null;
  hasMore: boolean;
  deleted: boolean;
  fetchedAt: number;
  /** 已读取的尾页和上翻页的 JSON 长度，切回会话时沿用预读预算。 */
  historyCharacters: number;
}

export const SESSION_TAIL_CACHE_LIMIT = 8;

// 本机快照放进尾页缓存但不算新鲜：激活会话时先显示，再照常读最新尾页替换。
export function seedTailCache(): Map<string, SessionTail> {
  const snapshot = readTailSnapshot();
  if (!snapshot) return new Map();
  try {
    const page = chatHistoryPage(snapshot.payload, "本机会话快照");
    if (page.items.some((row) => row.session_id !== snapshot.sessionId)) return new Map();
    return new Map([[snapshot.sessionId, { items: page.items, throughSeq: page.throughSeq, beforeSeq: page.beforeSeq,
      hasMore: page.hasMore, deleted: page.deleted, fetchedAt: 0, historyCharacters: 0 }]]);
  } catch { return new Map(); }
}
// 新鲜快照激活时不再重复拉尾页；超过窗口或实时跟随断档仍回到权威分页。
export const SESSION_TAIL_FRESH_MS = 30_000;

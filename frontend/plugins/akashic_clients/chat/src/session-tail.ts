import type { TimelineMessage } from "./message-timeline";
import { chatHistoryPage } from "./web-chat-data";
import { readTailSnapshot } from "./tail-storage";

/** 回访会话时先展示的尾页快照；只做展示缓存，事实仍以服务端分页与实时帧为准。 */
export interface SessionTail {
  items: TimelineMessage[];
  throughSeq: number;
  beforeSeq: number | null;
  hasMore: boolean;
  deleted: boolean;
  pendingSnapshot?: unknown;
  /** 已读取的尾页和上翻页的 JSON 长度，切回会话时沿用预读预算。 */
  historyCharacters: number;
}

export const SESSION_TAIL_CACHE_LIMIT = 8;

export async function storedTail(sessionId: string): Promise<SessionTail | null> {
  const payload = await readTailSnapshot(sessionId);
  if (!payload) return null;
  try {
    const page = chatHistoryPage(payload, "本机会话快照");
    if (page.items.some((row) => row.session_id !== sessionId)
      || (page.items.at(-1)?.seq ?? -1) !== page.throughSeq) return null;
    return { ...page, historyCharacters: 0 };
  } catch { return null; }
}

// 回复状态缓存的复用时间窗口。
export const SESSION_TAIL_FRESH_MS = 30_000;

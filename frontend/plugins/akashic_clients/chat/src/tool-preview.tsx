import { createContext, useContext, useEffect, useState } from "react";
import { type TimelineMessage, mergeTimelineMessages, readTimelineMessage, toolPreview } from "./message-timeline";
import { saveToolMessage } from "./tail-storage";
import { ChatRequestError, fetchChatJson } from "./web-chat-data";

export const ToolMessageContext = createContext<(message: TimelineMessage) => void>(() => {});
export const SurfaceToolLoader = createContext<((message: TimelineMessage) => Promise<void>) | undefined>(undefined);
const requests = new WeakMap<TimelineMessage, Promise<TimelineMessage>>();

async function fetchFull(preview: TimelineMessage) {
  const session = `/api/chat/sessions/${encodeURIComponent(preview.session_id)}`;
  let raw: unknown;
  try {
    raw = await fetchChatJson(`${session}/message?message_id=${encodeURIComponent(preview.id)}`);
  } catch (error) {
    // 热更回滚后，旧服务可按 seq 读取同一条未裁剪的消息。两条路径都要核对身份。
    if (!(error instanceof ChatRequestError) || (error.status !== 404 && error.status !== 405)) throw error;
    const url = `${session}/messages?after_seq=${preview.seq - 1}&through_seq=${preview.seq}&page_size=1`;
    const page = await fetchChatJson<{ items: unknown[] }>(url);
    raw = page.items[0];
  }
  const full = readTimelineMessage(raw);
  if (full.id !== preview.id || full.body.kind !== "tool_result" || toolPreview(full)) throw new Error("工具结果无效");
  mergeTimelineMessages([preview], [full]);
  saveToolMessage(full.session_id, full.id, raw);
  return full;
}

// 只在展开时挂载。预读、悬停和查找摘要不触发下载。
export function LoadToolResult({ preview }: { preview: TimelineMessage }) {
  const load = useContext(SurfaceToolLoader);
  const replace = useContext(ToolMessageContext);
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    if (failed) return;
    if (load) {
      void load(preview).catch(() => setFailed(true));
      return;
    }
    const request = requests.get(preview) ?? fetchFull(preview);
    requests.set(preview, request);
    void request.then(replace, () => {
      requests.delete(preview);
      setFailed(true);
    });
  }, [preview, failed, replace, load]);
  return failed ? <button type="button" onClick={() => setFailed(false)}>读取工具结果失败，重试</button>
    : <span role="status">正在读取完整工具结果…</span>;
}

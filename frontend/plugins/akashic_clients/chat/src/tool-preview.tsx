import { createContext, useContext, useEffect, useState } from "react";
import { type TimelineMessage, mergeTimelineMessages, readTimelineMessage, toolPreview } from "./message-timeline";
import { saveToolMessage } from "./tail-storage";
import { fetchChatJson } from "./web-chat-data";

export const ToolMessageContext = createContext<(message: TimelineMessage) => void>(() => {});
const requests = new WeakMap<TimelineMessage, Promise<TimelineMessage>>();

async function fetchFull(preview: TimelineMessage) {
  const url = `/api/chat/sessions/${encodeURIComponent(preview.session_id)}/messages/${encodeURIComponent(preview.id)}`;
  const raw = await fetchChatJson<unknown>(url);
  const full = readTimelineMessage(raw);
  if (full.id !== preview.id || full.body.kind !== "tool_result" || toolPreview(full)) throw new Error("工具结果无效");
  mergeTimelineMessages([preview], [full]);
  saveToolMessage(full.session_id, full.id, raw);
  return full;
}

// 只在展开时挂载。预读、悬停和查找摘要不触发下载。
export function LoadToolResult({ preview }: { preview: TimelineMessage }) {
  const replace = useContext(ToolMessageContext);
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    if (failed) return;
    const request = requests.get(preview) ?? fetchFull(preview);
    requests.set(preview, request);
    void request.then(replace, () => {
      requests.delete(preview);
      setFailed(true);
    });
  }, [preview, failed, replace]);
  return failed ? <button type="button" onClick={() => setFailed(false)}>读取工具结果失败，重试</button>
    : <span role="status">正在读取完整工具结果…</span>;
}

import type { TimelineMessage } from "@akashic/chat-app-v1";
import type { ChatItem } from "./types";

/** Convert the remote transcript to display facts, never into an Akashic session or ledger input. */
export function toTimeline(items: readonly ChatItem[], sessionId: string, running: boolean): TimelineMessage[] {
  const rows: TimelineMessage[] = [];
  const add = (item: ChatItem, body: TimelineMessage["body"], actor: TimelineMessage["actor"], suffix = "") => {
    const row: TimelineMessage = {
      id: `${sessionId}:${item.id}${suffix}`, session_id: sessionId, seq: rows.length + 1,
      timestamp: item.time && Number.isFinite(Date.parse(item.time)) ? item.time : "",
      author: actor, actor, source: "herdr", attachments: [], metadata: {}, body,
    };
    rows.push(row);
    return row;
  };
  const text = (value: string) => ({ kind: "text" as const, value });
  const settleAt = new Set<number>();
  let lastReply = -1;
  items.forEach((item, index) => {
    if (item.kind === "user" && lastReply !== -1) { settleAt.add(lastReply); lastReply = -1; }
    if (item.kind === "assistant") lastReply = index;
  });
  if (!running && lastReply !== -1) settleAt.add(lastReply);
  items.forEach((item, index) => {
    if (item.kind === "user") {
      const value = (item.text ?? "").split("\n").filter((line) => !line.trim().startsWith("附件图片路径:")).join("\n").trim();
      const row = add(item, { kind: "input", parts: value ? [text(value)] : [] }, "user");
      row.attachments = [...new Set(item.images ?? [])].map((path) => ({ artifact_id: path, kind: "image", filename: path.split("/").at(-1) ?? null, media_type: null, size_bytes: 0, sha256: "" }));
    } else if (item.kind === "assistant") {
      add(item, { kind: "output", finish: settleAt.has(index) ? "complete" : "continue", parts: [text(item.text ?? "")] }, "model");
    } else if (item.kind === "thinking") {
      add(item, { kind: "output", finish: "continue", parts: [{ kind: "herdr.thinking", display: "thinking", text: item.text ?? null }] }, "model");
    } else if (item.kind === "notice") {
      add(item, { kind: "output", finish: "quiet", parts: [{ kind: "context.notice", value: { text: item.text ?? "" } }] }, "host");
    } else if (item.tool) {
      const tool = item.tool;
      const shell = /^(exec|exec_command|shell|bash|run_command)$/i.test(tool.name);
      const call = add(item, { kind: "output", finish: "continue", parts: [{
        kind: "tool_call", name: tool.name, binding_id: tool.id, label: shell ? "运行命令" : undefined,
        icon: shell ? { kind: "lucide", name: "terminal" } : undefined,
        arguments: tool.summary && !tool.input?.description ? { ...tool.input, description: tool.summary } : (tool.input ?? {}),
      }] }, "model");
      if (tool.done) add(item, { kind: "tool_result", parts: tool.result ? [text(tool.result)] : [],
        call_ref: { message_id: call.id, part_index: 0 }, outcome: tool.is_error ? "error" : "success" }, "tool", ":result");
    }
  });
  return rows;
}

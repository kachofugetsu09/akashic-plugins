import type { TimelineMessage } from "@akashic/chat-app-v1";
import type { ChatItem } from "./types";

function toolPresentation(name: string): { label?: string; icon?: { kind: "lucide"; name: string } } {
  const low = name.toLowerCase();
  if (/^(exec|exec_command|shell|bash|run_command|container\.exec)$/.test(low)) {
    return { label: "运行命令", icon: { kind: "lucide", name: "terminal" } };
  }
  if (/^(apply_patch|edit|edit_file|multiedit|replace_file_content|multi_replace_file_content)$/.test(low)) {
    return { label: "修改文件", icon: { kind: "lucide", name: "file-diff" } };
  }
  if (/^(read|read_file|view_file|view_file_outline|view_code_item)$/.test(low)) {
    return { label: "读取文件", icon: { kind: "lucide", name: "file-text" } };
  }
  if (/^(write|write_file|write_to_file)$/.test(low)) {
    return { label: "写入文件", icon: { kind: "lucide", name: "file-plus" } };
  }
  if (/^(grep|grep_search)$/.test(low)) {
    return { label: "搜索内容", icon: { kind: "lucide", name: "search" } };
  }
  if (/^(glob|find_by_name|list_dir)$/.test(low)) {
    return { label: "查找文件", icon: { kind: "lucide", name: "folder-search" } };
  }
  if (/^(websearch|search_web)$/.test(low)) {
    return { label: "搜索网页", icon: { kind: "lucide", name: "globe" } };
  }
  if (/^(webfetch|read_url_content)$/.test(low)) {
    return { label: "获取网页", icon: { kind: "lucide", name: "globe" } };
  }
  if (/^(ask_user_question|ask_question)$/.test(low)) {
    return { label: "向用户确认", icon: { kind: "lucide", name: "help-circle" } };
  }
  return {};
}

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
      row.attachments = [...new Set(item.images ?? [])].map((path) => ({
        artifact_id: path, kind: "image", filename: path.split("/").at(-1) ?? null,
        media_type: null, size_bytes: 0, sha256: "",
      }));
    } else if (item.kind === "assistant") {
      add(item, { kind: "output", finish: settleAt.has(index) ? "complete" : "continue", parts: [text(item.text ?? "")] }, "model");
    } else if (item.kind === "thinking") {
      add(item, { kind: "output", finish: "continue", parts: [{ kind: "herdr.thinking", display: "thinking", text: item.text ?? null }] }, "model");
    } else if (item.kind === "notice") {
      add(item, { kind: "output", finish: "quiet", parts: [{ kind: "context.notice", value: { text: item.text ?? "" } }] }, "host");
    } else if (item.tool) {
      const tool = item.tool;
      const pres = toolPresentation(tool.name);
      const rawArgs = { ...(tool.input ?? {}) };
      if (tool.name.toLowerCase() === "apply_patch" && tool.diff && typeof rawArgs.patch === "string") {
        delete rawArgs.patch;
      }
      const args = tool.summary && !rawArgs.description ? { ...rawArgs, description: tool.summary } : rawArgs;
      const call = add(item, {
        kind: "output",
        finish: "continue",
        parts: [{
          kind: "tool_call",
          name: tool.name,
          binding_id: tool.id,
          label: pres.label,
          icon: pres.icon,
          arguments: args,
        }],
      }, "model");
      if (tool.done) {
        const resultText = tool.result || tool.diff || "";
        add(item, {
          kind: "tool_result",
          parts: resultText ? [text(resultText)] : [],
          call_ref: { message_id: call.id, part_index: 0 },
          outcome: tool.is_error ? "error" : "success",
        }, "tool", ":result");
      }
    }
  });
  return rows;
}

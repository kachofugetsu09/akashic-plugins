import type { PluginUiDefinition, ToolSummaryFacts, ToolTaskSummary } from "@akashic/chat-ui-v1";

const agentNames: Record<string, string> = {
  codex: "Codex", agy: "Agy", claude: "Claude Code", opencode: "OpenCode",
};

function record(value: unknown): Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value) ? value as Record<string, unknown> : {};
}

function text(value: unknown) {
  return typeof value === "string" ? value.trim() : "";
}

/** 卡片记录调用当时的回执。收到委托与完成委托是不同事件。 */
function describe({ name, status, arguments: input, value }: ToolSummaryFacts): ToolTaskSummary | null {
  if (name !== "herdr_spawn" && name !== "herdr_send" && name !== "herdr_follow") return null;
  const args = record(input);
  if (args.stop_watch_id) return null;
  const result = record(value);
  const agent = text(result.agent) || text(args.agent_kind) || (name === "herdr_spawn" ? "codex" : "");
  const pane = text(result.pane_id) || text(args.pane_id);
  const machine = text(result.machine_id) || text(args.machine_id) || "local";
  const task = text(args.title) || text(name === "herdr_spawn" ? args.prompt : args.text).split("\n", 1)[0];
  const title = name === "herdr_follow" ? "等待 " + (text(result.agent_name) || pane) + " 回复" : task;
  if (!title) return null;
  const card: ToolTaskSummary = {
    kind: "task",
    title: title.slice(0, 120),
    tags: [agentNames[agent] || "Herdr"],
    detail: [pane && machine + "/" + pane, text(args.model), text(args.effort), text(args.speed)].filter(Boolean).join(" · "),
    cwd: text(args.cwd) || undefined,
  };
  if (status === "running") return card;
  if (status === "error" || result.ok === false) {
    const label = name === "herdr_follow" ? "监听失败" : "派发异常";
    return { ...card, state: { label, tone: "error" }, preview: text(result.error) || undefined };
  }
  if (result.blocked_on_start || result.status === "blocked") {
    return { ...card, state: { label: "待确认", tone: "idle" }, preview: text(record(result.approval).question) || "查看现场问题后继续" };
  }
  if (result.ok !== true) return null;
  return {
    ...card,
    state: { label: name === "herdr_follow" ? "已监听" : "已派发", tone: "idle" },
    preview: result.watching ? "完成或需要输入时会通知本对话" : text(result.notice) || "本次未开启通知",
  };
}

const definition: PluginUiDefinition = { slots: { "tool.summary": { describe } } };
export default definition;

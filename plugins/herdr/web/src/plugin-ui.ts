import type { ComposerSuggestion, ComposerSuggestProvider, PluginUiDefinition, ToolSummaryFacts, ToolTaskSummary } from "@akashic/chat-ui-v1";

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
    detail: [pane.startsWith("@") ? pane : pane && machine + "/" + pane, text(args.model), text(args.effort), text(args.speed)].filter(Boolean).join(" · "),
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

const statusNames: Record<string, string> = {
  idle: "空闲", done: "已回复", working: "工作中", blocked: "等输入",
};

// 宿主随每次按键请求建议。只在连续输入时复用，实际投递总会重新核对收件人。
let recent: { until: number; rows: ComposerSuggestion[] } | undefined;
const mentions: ComposerSuggestProvider = {
  label: "Herdr 成员",
  sigils: ["@"],
  prefix: "@",
  empty: "没有可点名的 Agent",
  async load(context) {
    if (recent && performance.now() < recent.until) return recent.rows;
    const { items } = await context.query("mentions.list", {}, { cache: "none" });
    if (!Array.isArray(items)) throw new Error("无法读取 Herdr 成员");
    const rows = items.map((item: unknown) => {
      const row = record(item);
      const token = text(row.token);
      const agent = text(row.agent);
      if (!token.startsWith("herdr:") || !agent) throw new Error("Herdr 成员缺少地址");
      const title = text(row.title) || text(row.name);
      const label = [agentNames[agent] || agent, title].filter(Boolean).join(" · ");
      const description = [
        statusNames[text(row.status)] || "状态未知", text(row.project), text(row.branch), text(row.machine),
        title !== row.name ? text(row.name) : "",
      ].filter(Boolean).join(" · ");
      return { token, label, description };
    });
    recent = { rows, until: performance.now() + 1000 };
    return rows;
  },
};

const definition: PluginUiDefinition = {
  slots: { "tool.summary": { describe }, "composer.suggest": mentions },
};
export default definition;

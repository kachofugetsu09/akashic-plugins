import type { SurfaceTurnAnchor, TimelineMessage } from "@akashic/conversation-ui-v1";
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
  if (/^(task|agent|subagent|invoke_subagent|spawn_agent)$/.test(low)) {
    return { label: "委派任务", icon: { kind: "lucide", name: "git-branch" } };
  }
  if (/^(ask_user_question|ask_question)$/.test(low)) {
    return { label: "向用户确认", icon: { kind: "lucide", name: "help-circle" } };
  }
  if (/(?:^|[:_\s])render_visual$/.test(low)) {
    return { label: "绘制图表", icon: { kind: "lucide", name: "bar-chart-2" } };
  }
  if (/(?:^|[:_\s])design_show_html$/.test(low)) {
    return { label: "发布网页预览", icon: { kind: "lucide", name: "layout-template" } };
  }
  if (/(?:^|[:_\s])design_[a-z0-9_]+$/.test(low)) {
    return { label: "设计画布", icon: { kind: "lucide", name: "pen-tool" } };
  }
  return {};
}

function isTrivialPatchResult(result?: string | null): boolean {
  if (!result) return true;
  const trimmed = result.trim();
  if (!trimmed || trimmed === "{}" || trimmed === "ok" || trimmed === "Success.") return true;
  return /^Script completed[\s\S]*Output:\s*\{\s*\}$/.test(trimmed);
}

interface CachedTimelineRows {
  sessionId: string;
  seq: number;
  settled: boolean;
  rows: TimelineMessage[];
}

const timelineItemCache = new WeakMap<ChatItem, CachedTimelineRows>();

// Herdr uses byte cursors for IO. The surface only needs ordered, non-negative
// integers. Start midway through the safe range to leave room in both directions.
// Each item owns a call/body slot and a possible result slot. Expanding a folded
// run consumes its reserved slots without renumbering the following messages.
const INITIAL_SEQ = Math.floor(Number.MAX_SAFE_INTEGER / 2);
const span = (item: ChatItem) => 2 * (item.step_count ?? 1);

/** 将 Herdr transcript 映射为 Akashic 原生 TimelineMessage，完全复用宿主工具行、连续步骤折叠、Diff 与 TaskCard 样式。
 * 按 ChatItem 引用做逐项缓存（WeakMap），流式增量追加时历史消息保持引用稳定，避免击穿下游 React.memo。 */
export function toTimeline(items: readonly ChatItem[], sessionId: string, running: boolean): TimelineMessage[] {
  const rows: TimelineMessage[] = [];
  const text = (value: string) => ({ kind: "text" as const, value });
  const settleAt = new Set<number>();
  let lastReply = -1;
  let origin: number | undefined;
  let width = 0;
  items.forEach((item, index) => {
    if (origin === undefined) {
      const anchor = timelineItemCache.get(item);
      if (anchor?.sessionId === sessionId) origin = anchor.seq - width;
    }
    width += span(item);
    if (item.kind === "user" && lastReply !== -1) {
      settleAt.add(lastReply);
      lastReply = -1;
    }
    if (item.kind === "assistant") lastReply = index;
  });
  if (!running && lastReply !== -1) settleAt.add(lastReply);

  let nextSeq = origin !== undefined && origin >= 0 && Number.isSafeInteger(origin + width) ? origin : INITIAL_SEQ;
  items.forEach((item, index) => {
    const startSeq = nextSeq;
    nextSeq += span(item);
    const settled = settleAt.has(index);
    const cached = timelineItemCache.get(item);
    if (cached && cached.sessionId === sessionId && cached.seq === startSeq && cached.settled === settled) {
      for (const r of cached.rows) rows.push(r);
      return;
    }

    const built: TimelineMessage[] = [];
    const add = (src: ChatItem, body: TimelineMessage["body"], actor: TimelineMessage["actor"], suffix = "") => {
      const row: TimelineMessage = {
        id: `${sessionId}:${src.id}${suffix}`,
        session_id: sessionId,
        seq: startSeq + built.length,
        timestamp: src.time && Number.isFinite(Date.parse(src.time)) ? src.time : "",
        author: actor,
        actor,
        source: "herdr",
        attachments: [],
        metadata: {},
        body,
      };
      built.push(row);
      return row;
    };

    if (item.kind === "user") {
      const value = (item.text ?? "")
        .split("\n")
        .filter((line) => !line.trim().startsWith("附件图片路径:"))
        .join("\n")
        .trim();
      const row = add(item, { kind: "input", parts: value ? [text(value)] : [] }, "user");
      row.attachments = [...new Set(item.images ?? [])].map((path) => ({
        artifact_id: path,
        kind: "image",
        filename: path.split("/").at(-1) ?? null,
        media_type: null,
        size_bytes: 0,
        sha256: "",
      }));
    } else if (item.kind === "assistant") {
      add(
        item,
        { kind: "output", finish: settled ? "complete" : "continue", parts: [text(item.text ?? "")] },
        "model",
      );
    } else if (item.kind === "thinking") {
      add(
        item,
        { kind: "output", finish: "continue", parts: [{ kind: "herdr.thinking", display: "thinking", text: item.text ?? null }] },
        "model",
      );
    } else if (item.steps || item.history_gap) {
      const reference = item.history_gap ? "herdr-history" : "herdr-steps:" + item.id;
      const row = add(item, { kind: "output", finish: "quiet", parts: [{ kind: "artifact_ref", value: reference }] }, "host");
      row.attachments = [{ artifact_id: reference, kind: "file", filename: item.text ?? null,
        media_type: null, size_bytes: 0, sha256: "" }];
    } else if (item.kind === "notice") {
      add(item, { kind: "output", finish: "quiet", parts: [{ kind: "context.notice", value: { text: item.text ?? "" } }] }, "host");
    } else if (item.tool) {
      const tool = item.tool;
      const pres = toolPresentation(tool.name);
      const rawArgs: Record<string, unknown> = { ...tool.input };
      if (tool.name.toLowerCase() === "apply_patch" && tool.diff && typeof rawArgs.patch === "string") {
        delete rawArgs.patch;
      }
      const statsSuffix =
        tool.diff_stats && (tool.diff_stats.added > 0 || tool.diff_stats.removed > 0)
          ? ` (+${tool.diff_stats.added} -${tool.diff_stats.removed})`
          : "";
      const summary = tool.summary ? `${tool.summary}${statsSuffix}` : statsSuffix.trim();
      const args = summary && !rawArgs.description ? { ...rawArgs, description: summary } : rawArgs;
      const taskSummary = tool.task_summary
        ? {
            kind: "task" as const,
            title: tool.task_summary.title || tool.summary || "委派任务",
            tags: tool.task_summary.tags?.length
              ? tool.task_summary.tags
              : tool.task_summary.steps
                ? [`${tool.task_summary.steps} 步`]
                : undefined,
            detail:
              tool.task_summary.detail ||
              (tool.task_summary.tools?.length
                ? tool.task_summary.tools.map((x) => `${x.name}×${x.count}`).join(" · ")
                : undefined),
            preview: tool.task_summary.preview || tool.task_summary.summary || undefined,
            state: tool.task_summary.state ?? {
              label:
                tool.task_summary.status === "running"
                  ? "执行中"
                  : tool.task_summary.status === "error"
                    ? "异常"
                    : "已完成",
              tone:
                tool.task_summary.status === "running"
                  ? ("live" as const)
                  : tool.task_summary.status === "error"
                    ? ("error" as const)
                    : ("done" as const),
            },
          }
        : undefined;
      const call = add(
        item,
        {
          kind: "output",
          finish: "continue",
          parts: [
            {
              kind: "tool_call",
              name: tool.name,
              binding_id: tool.id,
              label: pres.label,
              icon: pres.icon,
              arguments: args,
              ...(taskSummary ? { task_summary: taskSummary } : {}),
            },
          ],
        },
        "model",
      );
      if (tool.done) {
        if (!tool.is_error && tool.visual?.id) {
          const refId = `herdr-visual:${tool.visual.id}`;
          const visualRow = add(
            item,
            {
              kind: "tool_result",
              parts: [{ kind: "artifact_ref", value: refId }],
              call_ref: { message_id: call.id, part_index: 0 },
              outcome: "success",
            },
            "tool",
            ":result",
          );
          visualRow.attachments = [
            {
              artifact_id: refId,
              kind: "file",
              filename: `${tool.visual.title || "交互图"}.html`,
              media_type: "text/html",
              size_bytes: 0,
              sha256: "",
            },
          ];
        } else {
          // Diff 优先于空洞的 `Script completed / {}`，使宿主原生 DiffViewer 直接渲染红绿行级对比。
          const preferDiff = Boolean(tool.diff) && isTrivialPatchResult(tool.result);
          const resultText = preferDiff
            ? tool.diff ?? ""
            : tool.result && tool.diff && !tool.result.includes(tool.diff.slice(0, 40))
              ? `${tool.diff}\n\n${tool.result}`
              : tool.result || tool.diff || "";
          add(
            item,
            {
              kind: "tool_result",
              truncated: Boolean(item.detail),
              parts: resultText ? [text(resultText)] : [],
              call_ref: { message_id: call.id, part_index: 0 },
              outcome: tool.is_error ? "error" : "success",
            },
            "tool",
            ":result",
          );
        }
      }
    }

    timelineItemCache.set(item, { sessionId, seq: startSeq, settled, rows: built });
    for (const r of built) rows.push(r);
  });
  return rows;
}

/** 提取每轮用户输入对应的标尺锚点，供宿主右侧极简 Turn Ruler 渲染。 */
export function extractTurnAnchors(timeline: readonly TimelineMessage[]): SurfaceTurnAnchor[] {
  const anchors: SurfaceTurnAnchor[] = [];
  for (const row of timeline) {
    if (row.body.kind !== "input") continue;
    const raw = row.body.parts
      .map((p) => (p.kind === "text" && "value" in p && typeof p.value === "string" ? p.value : ""))
      .join(" ")
      .replace(/\s+/g, " ")
      .trim();
    anchors.push({
      id: row.id,
      label: raw ? (raw.length > 36 ? `${raw.slice(0, 36)}…` : raw) : `第 ${anchors.length + 1} 轮`,
    });
  }
  return anchors;
}

export interface ChangedFileEntry {
  readonly path: string;
  readonly added: number;
  readonly removed: number;
  readonly diff: string;
}

export interface ChangedFilesSummary {
  readonly files: readonly ChangedFileEntry[];
  readonly totalAdded: number;
  readonly totalRemoved: number;
}

/** 汇总当前会话已触及的文件改动，供对话底部折叠式「改动文件」细条展示。 */
export function extractChangedFiles(items: readonly ChatItem[]): ChangedFilesSummary {
  const byFile = new Map<string, { added: number; removed: number; diffs: string[] }>();
  for (const item of items) {
    if (item.kind !== "tool" || !item.tool) continue;
    const t = item.tool;
    if (!t.diff && !t.diff_stats) continue;
    const paths = t.diff_stats?.files?.length
      ? t.diff_stats.files
      : typeof t.input?.file_path === "string"
        ? [t.input.file_path]
        : typeof t.input?.path === "string"
          ? [t.input.path]
          : typeof t.input?.TargetFile === "string"
            ? [t.input.TargetFile]
            : t.summary
              ? [t.summary]
              : [];
    if (!paths.length) continue;
    const added = t.diff_stats?.added ?? 0;
    const removed = t.diff_stats?.removed ?? 0;
    const perAdded = paths.length === 1 ? added : Math.ceil(added / paths.length);
    const perRemoved = paths.length === 1 ? removed : Math.ceil(removed / paths.length);
    for (const p of paths) {
      const clean = p.trim();
      if (!clean) continue;
      const cur = byFile.get(clean) ?? { added: 0, removed: 0, diffs: [] };
      cur.added += perAdded;
      cur.removed += perRemoved;
      if (t.diff) cur.diffs.push(t.diff);
      byFile.set(clean, cur);
    }
  }
  let totalAdded = 0;
  let totalRemoved = 0;
  const files: ChangedFileEntry[] = [];
  for (const [path, info] of byFile.entries()) {
    totalAdded += info.added;
    totalRemoved += info.removed;
    files.push({ path, added: info.added, removed: info.removed, diff: info.diffs.join("\n\n") });
  }
  return { files, totalAdded, totalRemoved };
}

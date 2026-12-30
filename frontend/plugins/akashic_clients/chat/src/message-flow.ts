import {
  historyTranscript,
  isPublishedBody,
  isTimelinePartVisible,
  readToolIcon,
  timelineToolOutput,
  toolPreview,
  type OwnerPart,
  type TimelineAttachment,
  type TimelineMessage,
  type TimelinePart,
} from "./message-timeline";
import type { AgentBlock, ToolBlock } from "./chat-message";
import type { SentAttachmentItem } from "./attachment-card";
import type { ToolTaskSummary } from "@akashic/chat-ui-v1";
import { agentBlockFindText } from "./tool-details";

export type FlowItem =
  | { kind: "thinking"; key: string; origin: TimelineMessage; index: number; part: TimelinePart; content: string }
  | { kind: "tool"; key: string; origin: TimelineMessage; index: number; part: TimelinePart; block: ToolBlock }
  | { kind: "narration"; key: string; origin: TimelineMessage; index: number; part: TimelinePart; text: string }
  | { kind: "notice"; key: string; origin: TimelineMessage; index: number; part: TimelinePart; text: string }
  | { kind: "owner-part"; key: string; origin: TimelineMessage; index: number; part: OwnerPart }
  | { kind: "part"; key: string; origin: TimelineMessage; index: number; part: TimelinePart };

/** 组内全部成员按 part 顺序展开成独立流项：思考、工具、中途正文、末条正文各归原位。 */
export function timelineFlow(messages: TimelineMessage[], finalId: string | undefined, toolResults: ReadonlyMap<string, TimelineMessage>, active = false): FlowItem[] {
  return messages.flatMap((origin) => origin.body.kind !== "output" ? [] :
    origin.body.parts.map((part, index) => ({ part, index }))
    // 上下文提示发生在生成之前，排在思考之前；思考再排在正文之前。
    .sort((left, right) => flowRank(right.part) - flowRank(left.part))
    .flatMap(({ part, index }): FlowItem[] => {
      const key = `${origin.id}:${index}`;
      if ("display" in part) {
        return part.display === "thinking" && part.text ? [{ kind: "thinking", key, origin, index, part, content: part.text }]
          : part.display === "part" ? [{ kind: "owner-part", key, origin, index, part }] : [];
      }
      if ("archive" in part) {
        return part.kind === "history.transcript"
          ? historyBlocks(part.archive).flatMap((block, blockIndex): FlowItem[] => block.kind === "thinking"
            ? [{ kind: "thinking", key: `${key}:h${blockIndex}`, origin, index, part, content: block.content }]
            : block.kind === "text"
            ? [{ kind: "narration", key: `${key}:h${blockIndex}`, origin, index, part, text: block.content }]
            : [{ kind: "tool", key: `${key}:h${blockIndex}`, origin, index, part, block }])
          : [];
      }
      if (part.kind === "tool_call") {
        const result = toolResults.get(key);
        const outcome = result?.body.kind === "tool_result" ? result.body.outcome : null;
        return [{ kind: "tool", key, origin, index, part, block: {
          kind: "tool", callId: key, name: part.name, owner: part.owner, icon: readToolIcon(part.icon),
          label: typeof part.label === "string" && part.label.trim() ? part.label.trim() : undefined,
          taskSummary: part.task_summary,
          input: part.arguments,
          preview: result && toolPreview(result) ? result : undefined,
          output: result ? timelineToolOutput(result) : undefined,
          attachments: toolImages(result),
          status: outcome === null ? active ? "input-available" : "output-unknown" : outcome === "success" ? "output-available" : "output-error",
          errorText: outcome === null && !active ? "未收到工具回执；外部效果可能已经发生，请先检查状态。"
            : outcome && outcome !== "success" ? outcomeLabels[outcome] : undefined } }];
      }
      if (part.kind === "context.notice") return [{ kind: "notice", key, origin, index, part, text: part.value.text }];
      if (origin.id === finalId || isPublishedBody(origin)) {
        return isTimelinePartVisible(part) ? [{ kind: "part", key, origin, index, part }] : [];
      }
      if (part.kind === "text" && isTimelinePartVisible(part)) {
        return [{ kind: "narration", key, origin, index, part, text: part.value }];
      }
      return [];
    }));
}

// 只有图片观察进调用卡片；文件附件仍作为回复插图展示，不在卡片里重复。
function toolImages(result: TimelineMessage | undefined): SentAttachmentItem[] | undefined {
  const images = result?.attachments.filter((ref) => ref.kind === "image") ?? [];
  return images.length ? images.map(timelineAttachmentItem) : undefined;
}

export function flowRank(part: TimelinePart): number {
  if ("display" in part) return part.display === "thinking" ? 1 : 0;
  return part.kind === "context.notice" ? 2 : 0;
}

type ToolFlowItem = Extract<FlowItem, { kind: "tool" }>;
export type TaskFlowMember = { item: ToolFlowItem; task: ToolTaskSummary };

export function timelineAttachmentItem(ref: TimelineAttachment): SentAttachmentItem {
  return { id: ref.artifact_id, name: ref.filename ?? "附件", mediaType: ref.media_type ?? undefined,
    url: `/api/chat/artifacts/${encodeURIComponent(ref.artifact_id)}`, sizeBytes: ref.size_bytes };
}

/** 将归档转换成既有过程组件的展示块，原日志不变。 */
export function historyBlocks(archive: unknown): AgentBlock[] {
  const groups = historyTranscript(archive);
  return groups?.flatMap((group, index): AgentBlock[] => [
    ...(group.thinking ? [{ kind: "thinking" as const, content: group.thinking }] : []),
    ...(group.text ? [{ kind: "text" as const, content: group.text }] : []),
    ...group.calls.map((call, callIndex) => ({ kind: "tool" as const,
      callId: `history-${index}-${callIndex}`, name: call.name, input: call.arguments,
      output: call.result, status: "output-available" as const, errorText: undefined })),
  ]) ?? [];
}
export const outcomeLabels = { success: "成功", denied: "已拒绝", error: "失败", interrupted: "已中断" };

export function flowItemFindText(item: FlowItem): string {
  return item.kind === "thinking" ? item.content
    : item.kind === "tool" ? agentBlockFindText(item.block)
    : item.kind === "narration" || item.kind === "notice" ? item.text : "";
}

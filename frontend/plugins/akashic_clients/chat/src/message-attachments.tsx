import type { TimelineAttachment, TimelineMessage } from "./message-timeline";
import { memo, type ReactNode, useLayoutEffect, useRef } from "react";
import { PluginUiSlot } from "./plugin-ui-runtime";
import { SentAttachments } from "./attachment-card";
import { timelineAttachmentItem } from "./message-flow";
import { Download } from "lucide-react";
import { MentionText } from "./composer-suggest";
import type { MessageAttachment } from "./chat-message";

export interface TimelineAttachmentOrigin {
  kind: TimelineMessage["body"]["kind"];
  author: string;
  tool: string | null;
  /** 附件所在消息的时间（ISO 8601）。 */
  at: string;
}

// 插件按来源决定是否认领附件；工具结果附带产生它的工具名，缺少调用记录时为 null。
export function attachmentOrigin(message: TimelineMessage, lookupMessage: (id: string) => TimelineMessage | undefined): TimelineAttachmentOrigin {
  const body = message.body;
  if (body.kind !== "tool_result") return { kind: body.kind, author: message.author, tool: null, at: message.timestamp };
  const call = lookupMessage(body.call_ref.message_id);
  const part = call?.body.kind === "control" ? undefined : call?.body.parts[body.call_ref.part_index];
  return { kind: body.kind, author: message.author, tool: part?.kind === "tool_call" && !("display" in part) ? part.name : null, at: message.timestamp };
}

/** 保留一个稳定的插图容器；插件退出后用原消息文字降级，平滑收起高度。 */
export function MessageAttachmentFigure({ attachment, origin, sessionId, messageId, fallback }: {
  attachment: TimelineAttachment; origin: TimelineAttachmentOrigin;
  sessionId: string; messageId: string; fallback: ReactNode;
}) {
  const box = useRef<HTMLElement>(null);
  const content = useRef<HTMLDivElement>(null);
  useLayoutEffect(() => {
    const outer = box.current!, inner = content.current!;
    // 内容到达撑开时直接到位，只有插件退出降级变矮才过渡：切回会话时附件异步长高，
    // 若也动画，整页会在 300ms 里每帧跟着追滚动。
    const measure = () => {
      const next = inner.getBoundingClientRect().height;
      outer.style.transition = next >= outer.getBoundingClientRect().height ? "none" : "";
      outer.style.height = `${next}px`;
    };
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(inner);
    return () => observer.disconnect();
  }, []);
  return <section ref={box} className="message-figure" aria-label="回复附件">
    <div ref={content}>
      <PluginUiSlot name="message.attachment" quiet sessionId={sessionId} messageId={messageId}
        block={{ ...attachment, origin }} fallback={fallback}
        errorFallback={<SentAttachments items={[timelineAttachmentItem(attachment)]} />} />
      <a className="message-figure-download" href={`/api/chat/artifacts/${encodeURIComponent(attachment.artifact_id)}`}
        download={attachment.filename ?? "附件"} aria-label={`下载源文件 ${attachment.filename ?? "附件"}`}><Download size={16} aria-hidden="true" /></a>
    </div>
  </section>;
}

// 用户的纯文本输入：已知技能的 /名称 显示成提及。
export function UserPlainText({ text }: { text: string }) {
  return <p className="plain-message-response"><MentionText text={text} /></p>;
}

export const MessageAttachments = memo(function MessageAttachments({ attachments, pending }: { attachments: MessageAttachment[]; pending: boolean }) {
  // 发送中的附件还是本地 Blob：骨架闪烁到上传完成换成服务端附件。
  return <SentAttachments pending={pending && attachments.some((item) => item.url.startsWith("blob:"))}
    items={attachments.map((item) => ({ id: item.id, name: item.filename ?? "附件", mediaType: item.mediaType, url: item.url, sizeBytes: item.sizeBytes }))} />;
});

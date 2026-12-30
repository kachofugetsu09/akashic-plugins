import { isGeneratingChatStatus, type ChatStatus } from "./web-chat-status";
import { usePromptInputAttachments } from "@/components/ai-elements/prompt-input";
import { ComposerActionButton } from "./composer-action";

// 生成中输入框有文字时按钮是插话，空着才是停止。
export function ComposerSubmit({ input, status, stopPending, steerable, hasReferences, onStop, disabled }: {
  input: string; status: ChatStatus; stopPending: boolean; steerable: boolean; hasReferences: boolean;
  onStop: () => void; disabled: boolean;
}) {
  const attachments = usePromptInputAttachments();
  const generating = isGeneratingChatStatus(status);
  const steering = generating && steerable && status !== "uploading" && !stopPending && Boolean(input.trim());
  const stopMode = generating && !steering;
  // 正在停止时用 aria-disabled 而非 disabled：禁用按钮会被浏览器夺走键盘焦点，状态只剩读屏文本。
  const stopping = generating && stopPending;
  return <ComposerActionButton
    data-perf={stopMode ? undefined : "chat.message.send"}
    mode={stopMode ? "stop" : "send"}
    label={stopPending ? "正在停止" : status === "uploading" ? "取消上传" : steering ? "插到下一步" : generating ? "中止回答" : "发送消息"}
    type={stopMode ? "button" : "submit"}
    title={steering ? "不打断本轮，下一步交给模型" : undefined}
    aria-disabled={stopping || undefined}
    onClick={stopMode ? (event) => {
      // 取消会把同一按钮变回 submit；先阻断这次点击的默认提交。
      event.preventDefault();
      if (!stopping) onStop();
    } : undefined}
    disabled={!stopMode && (stopPending || disabled || (!input.trim() && attachments.files.length === 0 && !hasReferences))}
  />;
}

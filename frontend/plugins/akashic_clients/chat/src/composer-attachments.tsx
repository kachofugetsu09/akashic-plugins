import { PromptInputButton, type PromptInputFile, usePromptInputAttachments } from "@/components/ai-elements/prompt-input";
import { FileText, FolderOpen, ImageIcon, Paperclip } from "lucide-react";
import { type CSSProperties, type RefObject, useEffect, useLayoutEffect, useRef } from "react";
import { AttachmentCard, attachmentCardKind, isTextLike, readAttachmentText, useAttachmentPreview, useTextFacts } from "./attachment-card";
import { createPortal, flushSync } from "react-dom";
import { chatPortalRoot } from "./chat-layout";
import { chatLayerOpen, inChat } from "./chat-host";

export function ComposerAttachmentButton() {
  const attachments = usePromptInputAttachments();
  return (
    <PromptInputButton
      aria-label="添加文件"
      className="composer-tool"
      tooltip="添加文件"
      onClick={() => attachments.openFileDialog()}
    >
      <Paperclip size={18} />
    </PromptInputButton>
  );
}

// 输入卡里的附件托盘：单行横滚，溢出一侧渐隐；新卡入列后滚到末尾。
// 删除用 View Transition：被删的卡缩小淡出，其余卡平滑补位；聚焦卡上按 Delete/Backspace 删，焦点移到相邻卡或回到输入框。
export function ComposerAttachments({ onPresenceChange, onRestoreText }: {
  onPresenceChange: (hasAttachments: boolean) => void;
  onRestoreText: (text: string) => void;
}) {
  const attachments = usePromptInputAttachments();
  const { files } = attachments;
  const trayRef = useRef<HTMLDivElement>(null);
  const transitionRef = useRef<ViewTransition | null>(null);
  const preview = useAttachmentPreview();
  const hasAttachments = files.length > 0;
  // 附件与展开状态要在同一帧生效，避免首帧把托盘挤进固定高度的单行。
  useLayoutEffect(() => {
    onPresenceChange(hasAttachments);
  }, [hasAttachments, onPresenceChange]);
  useTrayEdges(trayRef, files.length);
  const remove = (id: string, refocus: boolean) => {
    const index = files.findIndex((file) => file.id === id);
    const next = files[index + 1] ?? files[index - 1];
    // 删掉最后一张后托盘卸载、ref 变空：正文框要在删除前取好。
    const textarea = trayRef.current?.closest("form")?.querySelector("textarea");
    const apply = () => {
      flushSync(() => attachments.remove(id));
      if (!refocus) return;
      const target = next && trayRef.current?.querySelector<HTMLElement>(`[data-attachment-id="${next.id}"] .ak-attachment__surface`);
      (target ?? textarea)?.focus();
    };
    const tray = trayRef.current;
    if (!tray || !document.startViewTransition || window.matchMedia("(prefers-reduced-motion: reduce)").matches) return apply();
    tray.dataset.reflow = "";
    // 动画没放完又删一张：新过渡会跳过旧的，旧过渡的 ready 按预期拒绝；只由最新的过渡收尾。
    const transition = document.startViewTransition(apply);
    transitionRef.current = transition;
    transition.ready.catch(() => undefined);
    void transition.finished.finally(() => {
      if (transitionRef.current === transition) delete tray.dataset.reflow;
    });
  };
  if (!hasAttachments) return null;
  return <>
    <div ref={trayRef} className="composer-tray" data-akashic-private="container" role="list" aria-label={`附件，${files.length} 个`}>
      {files.map((file) => <div key={file.id} role="listitem" data-attachment-id={file.id} style={{ "--reflow-name": `attachment-${file.id}` } as CSSProperties}>
        <ComposerAttachment file={file} onRemove={(refocus) => remove(file.id, refocus)} onRestoreText={onRestoreText} onPreview={preview.open} />
      </div>)}
    </div>
    {preview.dialog}
  </>;
}

function ComposerAttachment({ file, onRemove, onRestoreText, onPreview }: {
  file: PromptInputFile;
  onRemove: (refocus: boolean) => void;
  onRestoreText: (text: string) => void;
  onPreview: ReturnType<typeof useAttachmentPreview>["open"];
}) {
  const name = file.filename || "未命名";
  const kind = attachmentCardKind(file.mediaType, name);
  const textual = kind === "paste" || (kind === "file" && isTextLike(file.mediaType, name));
  const facts = useTextFacts(file.url, textual);
  const media = kind === "image" || kind === "video";
  const restore = async () => {
    if (!file.url) return;
    onRestoreText(await readAttachmentText(file.url));
    onRemove(false);
  };
  return <AttachmentCard compact
    data={{ id: file.id, name, kind, mediaType: file.mediaType, url: file.url, sizeBytes: file.sizeBytes,
      lines: facts?.lines, previewText: kind === "paste" ? facts?.preview : undefined }}
    onOpen={!media && textual && file.url ? () => onPreview({ name, url: file.url!, sizeBytes: file.sizeBytes }) : undefined}
    onRemove={() => onRemove(false)}
    onEdit={kind === "paste" ? () => void restore() : undefined}
    onSurfaceKeyDown={(event) => {
      if (event.key !== "Delete" && event.key !== "Backspace") return;
      event.preventDefault();
      onRemove(true);
    }}
  />;
}

// 托盘两侧有被遮住的卡时渐隐提示还能滚；附件数变多时滚到末尾露出新卡。
function useTrayEdges(trayRef: RefObject<HTMLDivElement | null>, count: number) {
  const previous = useRef(count);
  // 必要 layout effect：渐隐取决于实际滚动宽度，绘制前算好，避免先露硬边再淡出。
  useLayoutEffect(() => {
    const tray = trayRef.current;
    if (!tray) return;
    const measure = () => {
      tray.toggleAttribute("data-fade-start", tray.scrollLeft > 1);
      tray.toggleAttribute("data-fade-end", tray.scrollLeft + tray.clientWidth < tray.scrollWidth - 1);
    };
    if (count > previous.current) tray.scrollTo({ left: tray.scrollWidth, behavior: "smooth" });
    previous.current = count;
    measure();
    const resize = new ResizeObserver(measure);
    resize.observe(tray);
    tray.addEventListener("scroll", measure, { passive: true });
    return () => {
      resize.disconnect();
      tray.removeEventListener("scroll", measure);
    };
  }, [trayRef, count]);
}

// 拖文件进窗口：整窗模糊遮罩，内缩的高亮框里三个图标依次浮起（Desktop ChatComposerDropScrim）。
// 挂到 body 上：输入卡祖先的 backdrop-filter 会成为 fixed 的包含块，遮罩会被困在卡片里。
export function ComposerDropScrim() {
  return createPortal(<div className="composer-drop-scrim" aria-hidden="true">
    <div className="composer-drop-scrim__ring">
      <span className="composer-drop-scrim__icons"><ImageIcon /><FileText /><FolderOpen /></span>
      松开以添加文件
    </div>
  </div>, chatPortalRoot());
}

// 文件拖进窗口任意位置都由输入区接住：卡片显示"松开以添加文件"，松开即入列（与粘贴、选择器同一条 add 路径）。
// 落在输入卡里的 drop 由 PromptInput 自己处理；落在别处时这里入列。
// 对话框、菜单、选择器打开或聊天未就绪时不入列、不显示强调态；已被其它放置区处理的拖放不干预。
// 无论是否入列，都阻止浏览器把文件当页面打开——那会直接离开聊天页、丢掉草稿。
export function WindowFileDrop({ enabled, onActiveChange }: { enabled: boolean; onActiveChange: (active: boolean) => void }) {
  const attachments = usePromptInputAttachments();
  const add = attachments.add;
  useEffect(() => {
    // 1. dragenter/dragleave 在每个元素上成对出入，用深度计数判断是否还在窗口内；拖到聊天以外（工作台等）不接。
    let depth = 0;
    const isFileDrag = (event: DragEvent) => Array.from(event.dataTransfer?.types ?? []).includes("Files")
      && inChat(event.target);
    const accepting = () => enabled && !chatLayerOpen();
    const reset = () => { depth = 0; onActiveChange(false); };
    const onEnter = (event: DragEvent) => {
      if (!isFileDrag(event)) return void onActiveChange(false);
      depth += 1;
      onActiveChange(accepting());
    };
    const onLeave = (event: DragEvent) => {
      if (!isFileDrag(event)) return;
      depth = Math.max(0, depth - 1);
      if (depth === 0 || event.relatedTarget === null) reset();
    };
    // 2. dragover 必须 preventDefault，drop 才会派发而不是被浏览器当作打开文件。
    const onOver = (event: DragEvent) => {
      if (!isFileDrag(event) || event.defaultPrevented) return;
      event.preventDefault();
      if (event.dataTransfer) event.dataTransfer.dropEffect = accepting() ? "copy" : "none";
    };
    // 3. 卡片内的 drop 已由 PromptInput 入列；其余位置在这里入列。
    const onDrop = (event: DragEvent) => {
      reset();
      if (!isFileDrag(event) || event.defaultPrevented) return;
      event.preventDefault();
      const insideComposer = event.target instanceof Element && event.target.closest("form.composer");
      if (accepting() && !insideComposer && event.dataTransfer?.files.length) {
        add(event.dataTransfer.files);
      }
    };
    window.addEventListener("dragenter", onEnter);
    window.addEventListener("dragleave", onLeave);
    window.addEventListener("dragover", onOver);
    window.addEventListener("drop", onDrop);
    window.addEventListener("dragend", reset);
    return () => {
      window.removeEventListener("dragenter", onEnter);
      window.removeEventListener("dragleave", onLeave);
      window.removeEventListener("dragover", onOver);
      window.removeEventListener("drop", onDrop);
      window.removeEventListener("dragend", reset);
    };
  }, [add, enabled, onActiveChange]);
  return null;
}

// 把 PromptInput 内部的附件添加方法桥接给 DesktopComposer 的 addQuote（用于 PDF 框选真图附件）。
export function ComposerAttachmentBridge({ onRegister }: { onRegister: (add: (files: File[]) => void) => void }) {
  const attachments = usePromptInputAttachments();
  useEffect(() => {
    onRegister((files) => attachments.add(files));
    return () => onRegister(() => {});
  }, [attachments, onRegister]);
  return null;
}

import type { WorkbenchQuote } from "./shell-workbench";
import {
  memo,
  type ChangeEvent,
  type FocusEvent,
  type KeyboardEvent as ReactKeyboardEvent,
  type ReactNode,
  type Ref,
  useCallback,
  useEffect,
  useImperativeHandle,
  useLayoutEffect,
  useRef,
  useState,
} from "react";
import { isGeneratingChatStatus, type ChatStatus } from "./web-chat-status";
import type { TimelineReply } from "./message-timeline";
import type { ComposerFile } from "@akashic/conversation-ui-v1";
import { setComposerBusy, type ComposerInputPart } from "./composer-contributions";
import { type SurfaceSuggestProvider, useComposerSuggest } from "./composer-suggest";
import { nextComposerExpanded } from "./composer-layout";
import {
  MAX_COMPOSER_QUOTES,
  addComposerQuote,
  adoptComposerQuotes,
  formatQuotesForMessage,
  quoteImageToFile,
  restoreComposerQuotes,
  takeComposerQuotes,
  useComposerQuotes,
} from "./composer-quotes";
import { adoptReferences, composerReferences, notifyReferencesSent, referenceParts, useComposerReferences } from "./composer-references";
import { ComposerReferences, useReferenceDrop } from "./composer-references-ui";
import { PromptInput, PromptInputBody, PromptInputFooter, PromptInputTextarea, PromptInputTools, touchOnly, type RejectReason } from "@/components/ai-elements/prompt-input";
import { PASTED_TEXT_NAME, VIDEO_EXT_PATTERN } from "./attachment-card";
import { ComposerAttachmentBridge, ComposerAttachmentButton, ComposerAttachments, ComposerDropScrim, WindowFileDrop } from "./composer-attachments";
import { ComposerQuotes } from "./composer-quotes-ui";
import { ComposerReply } from "./message-actions";
import { ComposerSubmit } from "./composer-submit";
import { PluginUiSlot } from "./plugin-ui-runtime";

export type { ComposerFile } from "@akashic/conversation-ui-v1";



/** 空态推荐等外部入口写入草稿的窄接口。 */
export interface ComposerApi {
  /** append：接在已有草稿之后（空行分隔），否则替换。 */
  insertDraft: (text: string, options?: { append?: boolean }) => void;
  /** 工作台引用：带图时走多模态图片附件，文本/代码/表格走上方索引 Chip，不往输入框硬塞大段原文。 */
  addQuote: (quote: WorkbenchQuote) => void;
  /** 把焦点交给输入框并把光标放到末尾（如选择回复引用之后）。 */
  focus: () => void;
  /** 取走当前草稿并清空它，用于把未发送的草稿带到另一个编辑位置。 */
  takeDraft: () => string;
}

/** Own transient editor state while the app controller owns transport and durable chat state. */
// 浮层打开时拖放属于浮层（chatLayerOpen）：窗口拖放让路。
// 服务端同样按文件名预检，流式导入时再核验视频容器。
const MiB = 1024 * 1024;
const fileLimit = () => 50 * MiB;
const chatLimit = (file: File) =>
  !file.type.startsWith("audio/") && VIDEO_EXT_PATTERN.test(file.name) ? 256 * MiB : fileLimit();
// 一条消息最多带的附件数（与 Desktop 相同）。
const MAX_ATTACHMENTS = 20;
// 粘贴的纯文本达到 4KB（UTF-8）就转成附件（与 Desktop 相同）。
const PASTE_AS_FILE_BYTES = 4096;

export const DesktopComposer = memo(function DesktopComposer({
  chatReady, canSend, sendProblem, draftKey, autoFocus = false, fresh = false, status, stopPending, replyTarget,
  onCancelReply, onSend, onSteer, onStop, scope, standalone = false, surfaceSuggest, attachmentAccept, attachmentMaxBytes, ref,
}: {
  chatReady: boolean;
  canSend: boolean;
  /** 不能发送的原因；输入框以 #chat-send-reason 关联它。 */
  sendProblem: string;
  draftKey: string;
  /** 空态（新会话/无消息）时输入框接收焦点。 */
  autoFocus?: boolean;
  /** 会话还没有消息；占位文案邀请开场，而不是"继续"。 */
  fresh?: boolean;
  status: ChatStatus;
  stopPending: boolean;
  replyTarget: TimelineReply | null;
  onCancelReply: () => void;
  onSend: (text: string, files: ComposerFile[], parts?: readonly ComposerInputPart[]) => Promise<string | undefined>;
  /** 生成中发出的纯文字：不打断本轮，下一步交给模型。 */
  /** 返回 false 表示服务端此刻不接纳插话（回合已结束或是后台回调），改走普通发送。 */
  onSteer?: (text: string) => Promise<boolean>;
  onStop: () => void;
  /** 新会话空态的「项目」选择：排在工具位最前、模型之前；发出首条消息后由标题行显示归属。 */
  scope?: ReactNode;
  /** 外部对话仍用同一编辑器，不挂载原生模型、会话引用与指令目录。 */
  standalone?: boolean;
  /** 外部对话面（如 Herdr）传入的补全数据源，复用原生 .composer-suggest 浮层。 */
  surfaceSuggest?: readonly SurfaceSuggestProvider[];
  attachmentAccept?: string;
  attachmentMaxBytes?: number;
  ref?: Ref<ComposerApi>;
}) {
  // 标签页文本草稿是展示状态，既不上传，也不创建 Message。
  const drafts = useRef(new Map<string, string>());
  const [draftVersion, setDraftVersion] = useState(0);
  const [draftStorageError, setDraftStorageError] = useState(false);
  let input = drafts.current.get(draftKey);
  if (input === undefined) {
    try { input = sessionStorage.getItem(`akashic.chat.draft:${draftKey}`) ?? ""; }
    catch (error) { if (!(error instanceof DOMException)) throw error; input = ""; }
    drafts.current.set(draftKey, input);
  }
  const setDraft = useCallback((key: string, text: string) => {
    drafts.current.set(key, text);
    try {
      if (text) sessionStorage.setItem(`akashic.chat.draft:${key}`, text);
      else sessionStorage.removeItem(`akashic.chat.draft:${key}`);
    } catch (error) {
      if (!(error instanceof DOMException)) throw error;
      setDraftStorageError(true);
    }
    setDraftVersion((version) => version + 1);
  }, []);
  const setInput = useCallback((text: string) => setDraft(draftKey, text), [draftKey, setDraft]);
  const textareaRef = useRef<HTMLTextAreaElement | null>(null);
  const addAttachmentRef = useRef<((files: File[]) => void) | null>(null);
  // 输入卡根节点：会话引用拖到这里就算投放。挂在整个卡片上比只挂输入框更好点中。
  const cardRef = useRef<HTMLFormElement | null>(null);
  useEffect(() => {
    if (autoFocus && chatReady) textareaRef.current?.focus({ preventScroll: true });
  }, [autoFocus, chatReady, draftKey]);
  const [expanded, setExpanded] = useState(false);
  const [hasAttachments, setHasAttachments] = useState(false);
  const syncExpanded = useCallback((textarea: HTMLTextAreaElement | null, text: string) => {
    setExpanded((wasExpanded) => nextComposerExpanded(
      wasExpanded,
      text,
      // 只在紧凑态读取一次溢出；展开后的宽度变化不能反向改写布局状态。
      () => textarea ? textarea.scrollHeight > textarea.clientHeight : false,
    ));
  }, []);
  // 输入框变窄（打开侧边面板、模型名变长、窗口缩小）时，已有草稿的单行可能放不下，按新宽度重判一次。
  useEffect(() => {
    const textarea = textareaRef.current;
    if (!textarea) return;
    let width: number | undefined;
    const observer = new ResizeObserver(([entry]) => {
      if (entry.contentRect.width === width) return;
      width = entry.contentRect.width;
      if (textarea.value) syncExpanded(textarea, textarea.value);
    });
    observer.observe(textarea);
    return () => observer.disconnect();
  }, [syncExpanded]);
  useImperativeHandle(ref, () => ({
    takeDraft: () => {
      const text = drafts.current.get(draftKey) ?? "";
      if (text) setDraft(draftKey, "");
      return text;
    },
    addQuote: (quote) => {
      let addedImage = false;
      if (quote.image) {
        const file = quoteImageToFile(quote.image);
        if (file && addAttachmentRef.current) {
          addAttachmentRef.current([file]);
          addedImage = true;
        }
      }
      if (!addedImage || quote.text.trim()) {
        const outcome = addComposerQuote(draftKey, quote);
        if (outcome === "full") {
          setNotice({ text: `一次最多添加 ${MAX_COMPOSER_QUOTES} 条文档引用`, ms: 2600 });
        }
      }
      setEngaged(true);
      window.requestAnimationFrame(() => {
        const textarea = textareaRef.current;
        if (!textarea) return;
        textarea.focus({ preventScroll: true });
        textarea.setSelectionRange(textarea.value.length, textarea.value.length);
      });
    },
    focus: () => window.requestAnimationFrame(() => {
      const textarea = textareaRef.current;
      if (!textarea) return;
      textarea.focus({ preventScroll: true });
      textarea.setSelectionRange(textarea.value.length, textarea.value.length);
    }),
    // 写入后把焦点与光标放到草稿末尾，用户接着补完即可。
    insertDraft: (text, options) => {
      const current = options?.append ? drafts.current.get(draftKey)?.trim() : "";
      const next = current ? `${current}\n\n${text}` : text;
      // 走浏览器的编辑命令整段替换：进原生撤销栈，误点"引用""放回输入框编辑"后 Ctrl+Z 即可撤回；
      // 它触发的 input 事件照常经 onInputChange 写回草稿与展开状态。不支持时退回直接写值。
      const textarea = textareaRef.current;
      if (textarea && !textarea.disabled) {
        textarea.focus();
        textarea.setSelectionRange(0, textarea.value.length);
        if (document.execCommand("insertText", false, next)) return;
      }
      setDraft(draftKey, next);
      window.requestAnimationFrame(() => {
        const textarea = textareaRef.current;
        if (!textarea) return;
        textarea.focus();
        textarea.setSelectionRange(textarea.value.length, textarea.value.length);
        // 放回的原文可能有多行：按实际溢出展开，与手动输入同一判定。
        syncExpanded(textarea, textarea.value);
      });
    },
  }), [draftKey, setDraft, syncExpanded]);
  const writeMention = useCallback((next: string) => {
    setInput(next);
    syncExpanded(textareaRef.current, next);
  }, [setInput, syncExpanded]);
  const mention = useComposerSuggest({
    value: input, scope: draftKey, textareaRef, setValue: writeMention, enabled: !standalone, surfaceProviders: surfaceSuggest,
  });
  const syncMention = mention.sync;
  const onInputChange = useCallback((event: ChangeEvent<HTMLTextAreaElement>) => {
    const next = event.target.value;
    setInput(next);
    syncExpanded(event.target, next);
    syncMention();
  }, [setInput, syncExpanded, syncMention]);
  const generating = isGeneratingChatStatus(status);
  // 布局阶段先写入，工具位插件在随后的失效回调里读到的就是新状态。
  useLayoutEffect(() => { if (!standalone) setComposerBusy(generating); }, [generating, standalone]);
  // 生成中只有纯文字能插进本轮；附件、回复引用与会话/文档引用都要等本轮结束。
  const references = useComposerReferences(draftKey);
  const quotes = useComposerQuotes(draftKey);
  const referenceDragActive = useReferenceDrop(cardRef, draftKey, chatReady && !standalone);
  const steerable = Boolean(onSteer) && generating && !hasAttachments && !replyTarget && references.length === 0 && quotes.length === 0;
  const submit = useCallback(async (text: string, files: ComposerFile[]) => {
    if (!canSend && !steerable) throw new Error(sendProblem || "聊天服务暂不可用，请稍后重试。");
    const wasExpanded = expanded;
    setInput("");
    setExpanded(false);
    // 会话引用随这条消息一起提交：引用是坐标，正文由模型用 read_session 去读。
    const sentReferences = composerReferences(draftKey);
    const sentQuotes = takeComposerQuotes(draftKey);
    const finalText = formatQuotesForMessage(sentQuotes, text);
    const parts = referenceParts(sentReferences);
    try {
      if (steerable && !files.length && await onSteer?.(finalText)) return undefined;
      const sessionId = await onSend(finalText, files, parts);
      // 引用属于这条已发出的消息；失败时保留，用户还能改一改再发。
      if (parts.length > 0) notifyReferencesSent(draftKey, sentReferences);
      // 首次接纳只是给同一编辑位置确定会话身份，后写的草稿随它保留。
      if (sessionId && draftKey.startsWith("new:")) {
        const next = drafts.current.get(draftKey) || "";
        adoptReferences(draftKey, sessionId);
        adoptComposerQuotes(draftKey, sessionId);
        setDraft(sessionId, next);
        setDraft(draftKey, "");
        return sessionId;
      }
      return undefined;
    } catch (error) {
      restoreComposerQuotes(draftKey, sentQuotes);
      const later = drafts.current.get(draftKey) || "";
      setDraft(draftKey, [text, later].filter(Boolean).join("\n\n"));
      setExpanded(wasExpanded);
      throw error;
    }
  }, [canSend, sendProblem, expanded, steerable, onSteer, onSend, setInput, setDraft, draftKey]);
  // 输入卡内一行轻提示（排队被拒、附件超限），自动消失；同一时间只有一条。
  const [notice, setNotice] = useState<{ text: string; ms: number; title?: string } | null>(null);
  useEffect(() => {
    if (!notice) return;
    const timer = window.setTimeout(() => setNotice(null), notice.ms);
    return () => window.clearTimeout(timer);
  }, [notice]);
  const surfaceLimit = useCallback(() => Math.min(attachmentMaxBytes ?? fileLimit(), fileLimit()), [attachmentMaxBytes]);
  const maxFileSize = standalone ? surfaceLimit : chatLimit;
  const rejectFiles = useCallback((files: File[], reason: RejectReason) => {
    const names = files.map((file) => file.name || "未命名");
    if (reason === "count") {
      setNotice({ text: `每条消息最多 ${MAX_ATTACHMENTS} 个附件，多出的 ${files.length} 个未添加`, ms: 4000, title: names.join("\n") });
      return;
    }
    // 过长的文件名中间省略：开头与带扩展名的结尾最能区分文件，完整名称放在 title 里。
    const first = [...names[0]].length > 40 ? `${[...names[0]].slice(0, 20).join("")}…${[...names[0]].slice(-16).join("")}` : names[0];
    const limit = maxFileSize(files[0]) / MiB;
    const message = names.length > 1
      ? `${names.length} 个附件过大，未添加。${standalone ? `单个上限 ${limit} MiB` : "视频上限 256 MiB，其他附件 50 MiB"}`
      : `${first} 超过 ${limit} MiB，未添加`;
    setNotice({ text: `${message}，请裁剪或压缩后重试。`, ms: 6000, title: names.join("\n") });
  }, [maxFileSize, standalone]);
  // 粘贴卡还原成文字：接在已有草稿之后，光标放到末尾。
  const restoreText = useCallback((text: string) => {
    const current = drafts.current.get(draftKey) ?? "";
    const next = current ? `${current}\n${text}` : text;
    setInput(next);
    window.requestAnimationFrame(() => {
      const textarea = textareaRef.current;
      if (!textarea) return;
      textarea.focus();
      textarea.setSelectionRange(next.length, next.length);
      syncExpanded(textarea, next);
    });
  }, [draftKey, setInput, syncExpanded]);
  const pasteAsFile = { bytes: PASTE_AS_FILE_BYTES, filename: PASTED_TEXT_NAME,
    onConverted: (lines: number) => setNotice({ text: `${lines} 行文本已作为附件（按住 Shift 粘贴可直接插入）`, ms: 3200 }) };
  const onComposerKeyDown = (event: ReactKeyboardEvent<HTMLTextAreaElement>) => {
    if (mention.onKeyDown(event)) return;
    steerOnEnter(event);
  };
  const steerOnEnter = (event: ReactKeyboardEvent<HTMLTextAreaElement>) => {
    // 生成中按回车把纯文字交给本轮的下一步；附件与引用要等本轮结束。
    const native = event.nativeEvent;
    if (event.key !== "Enter" || event.shiftKey || native.isComposing || native.keyCode === 229 || touchOnly()) return;
    const text = input.trim();
    if (!generating || !text) return;
    event.preventDefault();
    if (!steerable) return setNotice({ text: "带附件或引用的消息，本轮结束后再发送", ms: 2400 });
    setNotice(null);
    submit(text, []).catch((error: unknown) => setNotice({ text: error instanceof Error ? error.message : "插话没有送达", ms: 3200 }));
  };
  // 新建态保持舒适双行净卡（Claude Desktop 风），已进行对话默认单行净卡，多行或带附件/引用时自动展开。
  // 超限提示独占一行，不能与文本框挤在固定高度的紧凑栏里。
  const shellExpanded = fresh || expanded || hasAttachments || Boolean(notice) || Boolean(replyTarget)
    || references.length > 0 || quotes.length > 0;
  // 窄屏阅读时输入卡只保留一行。用户点进卡片才展开（程序 autofocus 不算）；
  // 焦点离开整张卡（含它弹出的模型菜单）才收回。
  const [engaged, setEngaged] = useState(false);
  const onComposerBlur = (event: FocusEvent<HTMLFormElement>) => {
    const next = event.relatedTarget;
    if (next instanceof Element && (event.currentTarget.contains(next) || next.closest("[data-radix-popper-content-wrapper]"))) return;
    setEngaged(false);
  };
  const resting = !engaged && !shellExpanded && !input.trim();
  const [fileDragActive, setFileDragActive] = useState(false);
  return (
    <>
    {draftStorageError ? <p role="status">浏览器无法保存本页草稿。刷新前请复制已输入的文字。</p> : null}
    {mention.menu ? <div className="composer-suggest-anchor">{mention.menu}</div> : null}
    <div className={`composer-shell${fresh ? " is-fresh" : ""}`}>
    <PromptInput
      ref={cardRef}
      className={`composer ${shellExpanded ? "is-expanded" : "is-compact"}${fresh ? " is-fresh" : ""} ${input.trim() || replyTarget ? "has-text" : "empty"}${resting ? " is-resting" : ""}${fileDragActive ? " is-drop-target" : ""}${referenceDragActive ? " is-reference-target" : ""}`}
      multiple
      accept={attachmentAccept}
      attachmentKey={draftKey}
      beforeInput={<>
        {notice ? <p className="composer-queue-refused" role="status" title={notice.title}>{notice.text}</p> : null}
        <ComposerAttachments onPresenceChange={setHasAttachments} onRestoreText={restoreText} />
      </>}
      maxFileSize={maxFileSize}
      maxFiles={MAX_ATTACHMENTS}
      onRejectFiles={rejectFiles}
      data-draft-version={draftVersion}
      onSubmit={(message) => {
        // 提示是关于这次输入的；发出后输入卡收成紧凑条，不该把上一条提示带进去。
        setNotice(null);
        // 触屏发送后收起键盘、输入卡回到静止态：接下来是读回复，半屏键盘和展开的工具行只会挡住它。
        if (!window.matchMedia("(hover: hover) and (pointer: fine)").matches) {
          setEngaged(false);
          // 触屏收起键盘会同步触发 Android WebView 视口重排，延后到下一帧不阻塞发送当帧（#2238）。
          const focused = document.activeElement instanceof HTMLElement ? document.activeElement : null;
          if (focused) window.requestAnimationFrame(() => { if (document.activeElement === focused) focused.blur(); });
        }
        return submit(message.text, message.files);
      }}
      onClick={(event) => {
        // 触摸的 click 在 pointerdown 之后按当时布局命中目标；展开必须等这次点击落定，
        // 否则工具行会顶到手指下，把点击送进模型选择。卡片空白处的点击等同点进输入框。
        const target = event.target instanceof Element ? event.target : null;
        // Leave native controls in the shared toolbar in charge of their own focus.
        if (target?.closest("button, a, input, select, label, summary, [role='button'], [data-radix-popper-content-wrapper]")) return;
        setEngaged(true);
        if (!target?.closest("textarea")) textareaRef.current?.focus({ preventScroll: true });
      }}
      onKeyDown={() => setEngaged(true)}
      onBlur={onComposerBlur}
    >
      {!standalone ? <WindowFileDrop enabled={chatReady} onActiveChange={setFileDragActive} /> : null}
      <ComposerAttachmentBridge onRegister={(fn) => { addAttachmentRef.current = fn; }} />
      {!standalone ? <ComposerReferences draftKey={draftKey} /> : null}
      {!standalone ? <ComposerQuotes draftKey={draftKey} sessionId={draftKey.startsWith("new:") ? "" : draftKey} /> : null}
      {replyTarget ? <ComposerReply author={replyTarget.author} preview={replyTarget.preview} onCancel={onCancelReply} /> : null}
      {fileDragActive ? <ComposerDropScrim /> : null}
      <PromptInputBody>
        <PromptInputTextarea
          ref={textareaRef}
          autoFocus={autoFocus}
          className="composer__textarea !min-h-0"
          data-akashic-private="content"
          value={input}
          onChange={onInputChange}
          onKeyDown={onComposerKeyDown}
          onSelect={syncMention}
          onBlur={mention.close}
          {...mention.inputProps}
          pasteAsFile={standalone ? undefined : pasteAsFile}
          aria-label="消息"
          aria-describedby={sendProblem ? "chat-send-reason" : undefined}
          disabled={!chatReady}
          placeholder={!canSend ? "先写下想说的话…" : fresh ? "说说想做什么…" : generating ? "补充或调整，下一步交给模型…" : "继续…"}
        />
      </PromptInputBody>
      <PromptInputFooter className="composer__bar">
        <PromptInputTools className="composer__trail">
          <ComposerAttachmentButton />
          <PluginUiSlot key={`actions:${draftKey}`} name="composer.actions" sessionId={draftKey.startsWith("new:") ? undefined : draftKey}
            refreshToken={generating ? 1 : 0} quiet />
          <ComposerSubmit input={input} status={status} stopPending={stopPending} steerable={steerable}
            hasReferences={references.length > 0 || quotes.length > 0} onStop={onStop} disabled={!canSend} />
        </PromptInputTools>
      </PromptInputFooter>
    </PromptInput>
    <div className="composer-chin" data-chat-composer-chin>
      {scope ? <div className="composer-chin__lead">{scope}</div> : null}
      {!standalone ? (
        <div className="composer-chin__trail">
          {/* 插件的输入框工具（随草稿重新挂载，不同新对话的选择互不串）。 */}
          <PluginUiSlot key={draftKey} name="composer.toolbar" sessionId={draftKey.startsWith("new:") ? undefined : draftKey}
            refreshToken={generating ? 1 : 0} quiet />
        </div>
      ) : null}
    </div>
    </div>
    </>
  );
});

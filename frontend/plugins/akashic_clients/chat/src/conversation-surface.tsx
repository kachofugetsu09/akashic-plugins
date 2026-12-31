import type { ConversationSurfaceState } from "@akashic/conversation-ui-v1";
export type { SurfaceTurnAnchor, ConversationSurfaceState } from "@akashic/conversation-ui-v1";
import { Suspense, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { TooltipProvider } from "@/components/ui/tooltip";
import { Conversation, ConversationContent } from "@/components/ai-elements/conversation";
import { ChatPortalContext, observeChatLayout } from "./chat-layout";
import { DesktopComposer, type ComposerApi } from "./desktop-composer";
import { DesktopTimelineMessages } from "./desktop-conversation";
import { useComposerClearance } from "./composer-clearance";
import {
  NarrowReadingChrome,
  ReadingReturnButton,
  SessionReadingMemory,
  SurfaceAutoScroll,
  ToggleKeepsPlace,
  TurnRail,
} from "./desktop-auto-scroll";
import { SelectionQuote } from "./selection-quote";
import { ReplyActivityView } from "./message-view";
import { MarkdownImageSource } from "./markdown-images";
import { PaperTooltipLayer } from "./paper-tooltip";
import { timelineReplyGroups, collectInlineImageHandles, timelineToolResults, type ReplyActivity } from "./message-timeline";
import { HistoryBoundary } from "./history-paging";
import { SurfaceToolLoader } from "./tool-preview";
import { WebUiErrorBoundary } from "./webui-error-boundary";

const noAction = () => {};
const noTurnAction = async () => {};

/** 跟随调用方的 React 树，共享上下文。每个实例独占布局观察器与弹层目标。 */
export function ConversationContentView({ state }: { state: ConversationSurfaceState }) {
  const [frame, setFrame] = useState<HTMLDivElement | null>(null);
  useLayoutEffect(() => frame ? observeChatLayout(frame, false) : undefined, [frame]);
  return <div className="akashic-chat" data-akashic-own-selection="" ref={setFrame}>
    {frame && <WebUiErrorBoundary><ChatPortalContext.Provider value={frame}><TooltipProvider><Suspense fallback={null}>
      <ConversationSurface state={state} />
    </Suspense></TooltipProvider></ChatPortalContext.Provider></WebUiErrorBoundary>}
  </div>;
}

function ConversationSurface({ state }: { state: ConversationSurfaceState }) {
  const {
    id, messages, busy, stopping = false, canSend, sendProblem = "", waiting, error,
    title, subtitle, navigation, headerActions, emptyState, tools, afterMessages,
    aboveComposer, hasOlder = false, loadingOlder = false, onLoadOlder,
    findOpen = false, onCloseFind, suggestProviders, send, onSteer, stop,
  } = state;
  const [copied, setCopied] = useState("");
  const [localError, setLocalError] = useState("");
  const [findQuery, setFindQuery] = useState("");
  const [findIndex, setFindIndex] = useState(0);
  const [sendNonce, setSendNonce] = useState(0);
  const editor = useRef<ComposerApi>(null);
  const composerWrap = useRef<HTMLDivElement>(null);
  const sectionRef = useRef<HTMLElement>(null);
  const messageElements = useRef(new Map<string, HTMLDivElement>());
  useComposerClearance(composerWrap);

  const active = useMemo<ReplyActivity[]>(() => busy && messages.length ? [{
    session_id: id, source: messages.at(-1)!.source, handle: `surface:${id}`, active: true, preview: null,
  }] : [], [busy, id, messages]);
  const grouping = useMemo(() => timelineReplyGroups(messages, active), [messages, active]);
  const toolResults = useMemo(() => timelineToolResults(messages), [messages]);
  const inlineImages = useMemo(() => collectInlineImageHandles(messages), [messages]);
  const committed = useMemo(() => new Set(messages.map((row) => row.id)), [messages]);
  const onError = (issue: unknown) => setLocalError(issue instanceof Error ? issue.message : String(issue));
  const openMarkdownImage = (event: React.MouseEvent) => {
    const images = state.markdownImages;
    if (!images || !(event.target instanceof Element)) return;
    const link = event.target.closest<HTMLAnchorElement>(".markdown-reading a[href]");
    if (!link) return;
    const path = images.resolve(link.getAttribute("href")!);
    if (!path) return;
    event.preventDefault();
    event.stopPropagation();
    // 等远程文件返回时可能已经切换会话。
    void images.load(path).then(
      (url) => { if (link.isConnected) images.open(url); },
      (error) => { if (link.isConnected) onError(error); },
    );
  };
  const fresh = id.startsWith("new:") && !busy && messages.length === 0;

  // 会话内查找（⌘F）匹配逻辑
  const findMatches = useMemo(() => {
    const q = findQuery.trim().toLowerCase();
    if (!findOpen || !q) return [] as string[];
    const hits: string[] = [];
    for (const msg of messages) {
      const parts = "parts" in msg.body ? msg.body.parts : [];
      const text = parts.map((p) => ("value" in p && typeof p.value === "string" ? p.value : "text" in p && typeof p.text === "string" ? p.text : "")).join(" ");
      if (text.toLowerCase().includes(q)) hits.push(msg.id);
    }
    return hits;
  }, [findOpen, findQuery, messages]);

  useEffect(() => {
    if (!findOpen || !findMatches.length) return;
    const idx = ((findIndex % findMatches.length) + findMatches.length) % findMatches.length;
    const targetId = findMatches[idx];
    messageElements.current.get(targetId)?.scrollIntoView({ behavior: "smooth", block: "center" });
  }, [findOpen, findMatches, findIndex]);

  return <main className="chat-shell" style={{ gridTemplateColumns: "minmax(0, 1fr)" }}>
    <section ref={sectionRef} className={`chat-main${fresh ? " is-empty" : ""}`}>
      <header className={`conversation-heading${fresh ? " is-blank" : ""}`}>{navigation}<div className="conversation-heading__stack">
        <h1 title={title}>{title}</h1>{subtitle ? <span className="conversation-heading__surface-subtitle" title={subtitle}>{subtitle}</span> : null}
      </div>{headerActions ? <div className="conversation-heading__actions">{headerActions}</div> : null}</header>
      {findOpen ? (
        <div className="surface-find-bar" role="search" aria-label="对话内查找">
          <input
            type="search"
            autoFocus
            value={findQuery}
            onChange={(e) => { setFindQuery(e.target.value); setFindIndex(0); }}
            onKeyDown={(e) => {
              if (e.key === "Escape") onCloseFind?.();
              else if (e.key === "Enter" && findMatches.length) {
                e.preventDefault();
                setFindIndex((n) => e.shiftKey ? n - 1 : n + 1);
              }
            }}
            placeholder="在当前对话中查找…"
          />
          <span className="surface-find-bar__count">
            {findQuery.trim() ? (findMatches.length ? `${((findIndex % findMatches.length) + findMatches.length) % findMatches.length + 1}/${findMatches.length}` : "0/0") : ""}
          </span>
          <button type="button" onClick={() => setFindIndex((n) => n - 1)} disabled={!findMatches.length} aria-label="上一处">↑</button>
          <button type="button" onClick={() => setFindIndex((n) => n + 1)} disabled={!findMatches.length} aria-label="下一处">↓</button>
          <button type="button" onClick={onCloseFind} aria-label="关闭查找">×</button>
        </div>
      ) : null}
      <MarkdownImageSource.Provider value={state.markdownImages}>
      <SurfaceToolLoader.Provider value={state.loadToolResult}>
      <Conversation key={id} className="conversation" resize="instant" onClickCapture={openMarkdownImage}>
        <ConversationContent className={fresh ? "conversation-content empty" : "conversation-content"}>
          {onLoadOlder && messages.length > 0 ? <HistoryBoundary direction="older" edgeId={messages[0].id}
            hasMore={hasOlder} loading={loadingOlder} onLoad={(_, request) => onLoadOlder(request)} /> : null}
          {messages.length ? <DesktopTimelineMessages standalone hasHistoryBoundary={Boolean(onLoadOlder)} findMessageId={findMatches[findIndex]} messages={messages} activities={active} replySynced
            actionsEnabled={false} copiedMessageId={copied} messageElementsRef={messageElements}
            renderAttachment={state.renderAttachment} onCopied={setCopied} onError={onError}
            onEditInput={(text) => editor.current?.insertDraft(text, { append: true })}
            onReply={noAction} onRetry={noTurnAction} onAbandon={noTurnAction} />
            : waiting ? <p className="history-switch-loading" role="status">{waiting}</p>
            : fresh && emptyState ? emptyState : null}
          {active.map((activity) => <ReplyActivityView standalone key={activity.handle} activity={activity}
            processMessages={grouping.active.get(activity.handle)} committed={committed} toolResults={toolResults} inlineImages={inlineImages} onError={onError} />)}
          {afterMessages}
        </ConversationContent>
        <SurfaceAutoScroll sessionId={id} messages={messages} busy={busy} sendNonce={sendNonce} />
        <NarrowReadingChrome />
        <ToggleKeepsPlace />
        <ReadingReturnButton generating={busy} />
        {messages.length ? <SelectionQuote onQuote={(text) => editor.current?.insertDraft(text, { append: true })} /> : null}
        <SessionReadingMemory
          sessionId={id}
          ready={!fresh && messages.length > 0 ? `${messages.length}:${messages[0]?.id ?? ""}` : ""}
        />
        <TurnRail revision={`${id}:${messages.length}:${messages[0]?.id ?? ""}`} />
      </Conversation>
      </SurfaceToolLoader.Provider>
      </MarkdownImageSource.Provider>
      <div ref={composerWrap} className={`composer-wrap${fresh ? " home" : ""}`}>
        {aboveComposer}
        {sendProblem ? <p className="chat-send-notice" role="status">{sendProblem}</p> : null}
        <DesktopComposer ref={editor} standalone surfaceSuggest={suggestProviders} attachmentAccept={state.attachmentAccept} attachmentMaxBytes={state.attachmentMaxBytes} chatReady canSend={canSend}
          sendProblem={sendProblem} draftKey={id} fresh={fresh} status={busy ? "streaming" : "idle"} stopPending={stopping}
          replyTarget={null} onCancelReply={noAction} onSteer={onSteer} onSend={async (text, files) => {
            setLocalError("");
            setSendNonce((n) => n + 1);
            try { return await send(text, files); } catch (issue) { onError(issue); throw issue; }
          }} onStop={stop ?? noAction} scope={tools} />
        {error || localError ? <p className="error-line" role="alert">{error || localError}</p> : null}
      </div>
      <PaperTooltipLayer />
    </section>
  </main>;
}

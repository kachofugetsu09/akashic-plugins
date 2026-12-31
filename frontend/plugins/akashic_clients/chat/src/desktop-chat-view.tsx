import { ToolMessageContext } from "./tool-preview";
import { hostLink } from "./chat-host";
import type { DesktopChatController } from "./use-desktop-chat-controller";
import React, { useCallback, useDeferredValue, useEffect, useMemo, useRef } from "react";
import { DesktopComposer, type ComposerApi } from "./desktop-composer";
import { useSidebarRail } from "./use-sidebar-rail";
import { useReplyImagePopup } from "./media-popup";
import { onWorkbenchQuote } from "./shell-workbench";
import {
  timelineInputStarts,
  timelineReplyGroups,
  timelineSourceKey,
  timelineSourceRefreshTokens,
  collectInlineImageHandles,
  timelineToolResults,
  type ReplyActivity,
  type TimelineReply,
} from "./message-timeline";
import { isGeneratingChatStatus } from "./web-chat-status";
import { DesktopConversationMessages, DesktopTimelineMessages, messageDayKey, withoutOrphanResults } from "./desktop-conversation";
import { useAssistantName } from "./assistant-name";
import { SessionHeadingTitle, useDocumentTitle } from "./session-heading";
import { useComposerClearance } from "./composer-clearance";
import { ThreadFind, useThreadFind } from "./thread-find";
import { NewChatScope } from "./new-chat-scope";
import { SidebarEdgePull, SidebarExpandButton } from "./sidebar-rail-controls";
import { DesktopSidebar } from "./desktop-sidebar";
import { SidebarPanelHost } from "./sidebar-panels";
import { CompactNavigation } from "./compact-navigation";
import { HeaderMeta } from "./header-meta";
import { PluginUiSlot } from "./plugin-ui-runtime";
import { HeaderActions } from "./header-actions";
import { NewChatIcon } from "./new-chat-icon";
import { Conversation, ConversationContent, ConversationEmptyState } from "@/components/ai-elements/conversation";
import { HistoryBoundary } from "./history-paging";
import { ReplyActivityView } from "./message-view";
import { ThinkingPlaceholder } from "./thinking-placeholder";
import { DesktopAutoScroll, NarrowReadingChrome, ReadingReturnButton, SessionReadingMemory, ToggleKeepsPlace, TurnRail } from "./desktop-auto-scroll";
import { MessageSelectionLayer } from "./message-selection";
import { MessageMenuHost } from "./message-info";
import { SelectionQuote } from "./selection-quote";
import { SteerCards } from "./steer-cards";
import { ComposerStatsLine } from "./composer-stats-line";
import { MaterialButton } from "../../../../../packages/akashic-theme/src/material-react";

interface DesktopChatViewProps {
  controller: DesktopChatController;
}

// 本轮停下后等这么久，服务端仍没把插话写进对话就退回输入框（正常结束时它会转成新一轮输入）。
const STEER_SETTLE_MS = 4000;

export function DesktopChatView({ controller }: DesktopChatViewProps) {
  const composerApi = useRef<ComposerApi | null>(null);
  const shellRef = useRef<HTMLDivElement | null>(null);
  const rail = useSidebarRail(shellRef);
  useReplyImagePopup();
  // 改一改再问：原文接在已有草稿之后，不覆盖用户正在写的内容。
  const editInput = useCallback((text: string) => composerApi.current?.insertDraft(text, { append: true }), []);
  // 工具区的“引用到对话”：宿主已核对过会话，这里再核对一次，切走后迟到的引用不写进别的会话草稿。
  useEffect(() => onWorkbenchQuote((quote) => {
    if (quote.session !== controller.activeSessionId) return;
    composerApi.current?.addQuote(quote);
  }), [controller.activeSessionId]);
  // 查找跳到很早的位置时显示那一段窗口：实时尾部（进行中的回复、本地消息）留在时间线里，回到最新时再出现。
  const historyWindow = controller.historyWindow.window;
  const shownTimeline = historyWindow?.items ?? controller.timelineMessages;
  const { replyFeed } = controller;
  const replyActivities = replyFeed.sources;
  const shownActivities = historyWindow ? NO_ACTIVITIES : replyActivities;
  const replyGroups = useMemo(() => timelineReplyGroups(shownTimeline, shownActivities), [shownTimeline, shownActivities]);
  const inputStarts = useMemo(() => timelineInputStarts(shownTimeline), [shownTimeline]);
  const refreshTokens = useMemo(() => timelineSourceRefreshTokens(shownTimeline, shownActivities, controller.timelineRefresh),
    [shownTimeline, shownActivities, controller.timelineRefresh]);
  const toolResults = useMemo(() => timelineToolResults(shownTimeline), [shownTimeline]);
  const inlineImages = useMemo(() => collectInlineImageHandles(shownTimeline), [shownTimeline]);
  const {
    surface, sidebarSessions, activeSessionId, pendingSessionId, chatReady, messages, timelineMessages, replyAvailable, status,
    streamStore, messageElementsRef, copiedMessageId, shellState, stopPending, liveToolToken,
    replyTarget, error, steers, steerMessage, withdrawSteer, reclaimSteers,
    canSend, sendProblem, draftKey,
    historyHasMore, historyLoading, historyLoadingOlder, loadOlderMessages, sessionRequested,
    activeSessionDeleted, restoringSessionIds, deleteSession, restoreSession, renameSession,
    activateSession, prefetchSessionTail, startNewChat, handleReplyMessage, handleCopiedMessage,
    reportError, cancelReply, sendMessage, retryTurn, abandonTurn, stopTurn, retry,
    navigationGroups,
  } = controller;
  // 改的是这条未发送草稿的归属，而不是换一份草稿：切过去后把原文接到目标位置已有草稿之后。
  const moveDraft = useCallback((switchScope: () => void) => {
    const text = composerApi.current?.takeDraft() ?? "";
    switchScope();
    if (text) window.setTimeout(() => composerApi.current?.insertDraft(text, { append: true }), 0);
  }, []);

  // 用户停止时插话由服务端作为下一轮输入送出；本轮停下一段时间仍没进入对话的才退回输入框。
  const returnSteers = useCallback(() => {
    reclaimSteers(STEER_SETTLE_MS).then((texts) => {
      if (texts.length) composerApi.current?.insertDraft(texts.join("\n\n"), { append: true });
    }).catch((error: unknown) => reportError(error));
  }, [reclaimSteers, reportError]);
  const withdrawToDraft = useCallback((id: string) => {
    withdrawSteer(id).then((text) => {
      if (text !== null) composerApi.current?.insertDraft(text, { append: true });
    }).catch((error: unknown) => reportError(error));
  }, [withdrawSteer, reportError]);
  // 本轮停下后定时核对仍挂着的插话：服务端还暂存（等不到下一步）或重启丢失的才退回输入框。
  const generating = isGeneratingChatStatus(status);
  useEffect(() => {
    if (generating || !steers.length) return;
    const timer = window.setTimeout(returnSteers, STEER_SETTLE_MS);
    return () => window.clearTimeout(timer);
  }, [generating, steers.length, returnSteers]);
  const shownHasMore = historyWindow ? historyWindow.olderSeq !== null : historyHasMore;
  const pagedTimeline = useMemo(() => withoutOrphanResults(shownTimeline, shownHasMore),
    [shownHasMore, shownTimeline]);
  // 选了回复引用就是要开始写：焦点直接进输入框（触屏会弹出键盘），不必再点一次。
  const replyTo = useCallback((reply: TimelineReply) => {
    handleReplyMessage(reply);
    composerApi.current?.focus();
  }, [handleReplyMessage]);
  const assistantName = useAssistantName();
  // 侧栏顶部目的地指向的对话以目的地的名字为标题（例如 Akashic），不再显示自动生成的会话标题。
  const destinationLabel = activeSessionId && controller.destination.value?.sessionId === activeSessionId
    ? controller.destination.value.label : undefined;
  const activeTitle = destinationLabel ?? (sidebarSessions.find((session) => session.active)?.title || "新会话");
  const activeGroup = navigationGroups.active;
  const headingTitle = activeGroup ? `${activeGroup.label} / ${activeTitle}` : activeTitle;
  useDocumentTitle(activeSessionId || activeGroup ? headingTitle : "", isGeneratingChatStatus(status), assistantName);
  const composerWrapRef = useRef<HTMLDivElement>(null);
  useComposerClearance(composerWrapRef);
  const find = useThreadFind();
  const findHost = useMemo(() => ({ sessionId: activeSessionId, reveal: controller.historyWindow.reveal }),
    [activeSessionId, controller.historyWindow.reveal]);
  const committed = useMemo(() => new Set(timelineMessages.map((message) => message.id)), [timelineMessages]);
  const hasMessages = messages.length + timelineMessages.length + replyActivities.length > 0;
  // 读取已有会话期间就按会话版式摆放：输入区停在底部，消息到达时不从屏幕中央跳下来。
  // 刷新或通知入口带着会话打开时，会话要等聊天就绪才开始读取；外壳需要配置、启动中或不可用时让给引导页。
  const shellStatus = shellState?.status ?? null;
  const sessionOpening = historyLoading || (sessionRequested && (shellStatus === null || shellStatus === "ready"));
  const historyFailed = controller.historyFailure !== null && !hasMessages;
  const conversationLayout = hasMessages || sessionOpening || historyFailed;
  // 新会话空态的「项目」选择放进输入卡工具位；元素按依赖记忆，输入卡的 memo 不因每次渲染失效。
  const newChatScope = useMemo(() => !conversationLayout && !activeSessionId ? <NewChatScope groups={navigationGroups}
    onStart={(ref) => moveDraft(() => navigationGroups.startChat(ref))} onUngrouped={() => moveDraft(startNewChat)} /> : null,
  [conversationLayout, activeSessionId, navigationGroups, moveDraft, startNewChat]);
  // 历史消息行上的回复/重试禁用态延后到低优先级帧更新，避免点击发送当帧同步重渲染全量历史（#2238）。
  const timelineActionsEnabled = useDeferredValue(status === "idle");

  return (
    <main className="chat-shell">
      <div className="chat-shell-body" ref={shellRef} style={rail.style} data-rail-collapsed={rail.collapsed || undefined}>
        <SidebarEdgePull rail={rail} />
        <DesktopSidebar
            surface={surface} sessions={sidebarSessions}
            activeSessionId={activeSessionId} pendingSessionId={pendingSessionId} chatReady={chatReady}
            groups={navigationGroups} navigationPins={controller.navigationPins} destination={controller.destination} onSelectSession={activateSession}
            onFindHere={hasMessages && activeSessionId ? find.openFind : undefined}
            onPrefetchSession={prefetchSessionTail}
            onNewChat={startNewChat} rail={rail} initialSessionRows={28}
            onDeleteSession={deleteSession}
            onRenameSession={renameSession}
          />
        {/* 面板外框挂在侧栏之外：手机上侧栏随导航抽屉卸载，面板仍要留着；短值随一轮回答结束重读。 */}
        <SidebarPanelHost sessionId={activeSessionId || undefined} refreshToken={generating ? "busy" : "idle"} />

        <section className={`chat-main${conversationLayout ? "" : " is-empty"}`} data-space-region="main">
        <header className={`conversation-heading${!activeSessionId && !activeGroup ? " is-blank" : ""}`}>
          {/* 宽屏侧栏收起后，展开入口落在标题行最前；紧凑外壳由样式隐藏，用抽屉。 */}
          <SidebarExpandButton rail={rail} />
          <CompactNavigation
            surface={surface} sessions={sidebarSessions}
            activeSessionId={activeSessionId} pendingSessionId={pendingSessionId} chatReady={chatReady}
            groups={navigationGroups} navigationPins={controller.navigationPins} destination={controller.destination} onSelectSession={activateSession}
            onFindHere={hasMessages && activeSessionId ? find.openFind : undefined}
            onPrefetchSession={prefetchSessionTail}
            onNewChat={startNewChat}
            onDeleteSession={deleteSession}
            onRenameSession={renameSession}
          />
          {/* 同一父节点下的兄弟 key 必须互不相同；共用会话 ID 会让 React 留下旧标题节点。 */}
          {/* 有会话时标题独占一行，所在分组与插件的说明项排在下面的说明行里。 */}
          {activeSessionId ? <div className="conversation-heading__stack">
            <SessionHeadingTitle key={`title:${activeSessionId}`} heading={activeTitle} value={activeTitle}
              onRename={!activeSessionDeleted && !destinationLabel ? (title) => renameSession(activeSessionId, title) : undefined} />
            <HeaderMeta key={`meta:${activeSessionId}`} sessionId={activeSessionId} project={activeGroup?.label} refreshToken={liveToolToken} />
          </div> : <SessionHeadingTitle key="title:" heading={headingTitle} value={activeTitle} />}
          {/* 插件在标题行右侧的标记；新的工具结果到达时通知插件重新读取会话状态。 */}
          {activeSessionId ? <PluginUiSlot key={`header:${activeSessionId}`} name="header.end" sessionId={activeSessionId}
            refreshToken={liveToolToken} quiet /> : null}
          {/* 查找与宿主动作（工作台）在宽屏逐个出现，紧凑外壳收进「⋯」；查找是手机上唯一的入口（没有 Ctrl/⌘F）。 */}
          {/* 窄屏没有常驻侧栏：新会话留在拇指可达的标题行，不必先打开抽屉；继承当前会话所在的分组。 */}
          <HeaderActions onFind={hasMessages ? () => find.openFind() : undefined} newChat={conversationLayout
            ? <button type="button" className="conversation-heading__new"
              aria-label={activeGroup ? `在 ${activeGroup.label} 中新建会话` : "新会话"} data-tip="新会话"
              onClick={() => activeGroup ? navigationGroups.startChat(activeGroup) : startNewChat()}>
              <NewChatIcon size={19} strokeWidth={1.5} />
            </button> : null} />
        </header>
        <Conversation className="conversation" resize="instant">
          <ConversationContent className={conversationLayout ? "conversation-content" : "conversation-content empty"} data-akashic-private="region">
            {historyFailed ? <div className="history-switch-loading is-failed" role="alert">
              <p>没能读取这段对话的记录{controller.historyFailure ? `：${controller.historyFailure}` : "。"}</p>
              <button type="button" onClick={controller.retryHistory}>重试</button>
            </div>
              : !hasMessages && sessionOpening ? <p className="history-switch-loading" role="status">正在读取消息</p>
              : !hasMessages ? <DesktopEmptyState shellStatus={shellStatus} sendProblem={sendProblem} assistantName={assistantName} /> : (
              <MessageRendererErrorBoundary>
                <HistoryBoundary key={historyWindow?.id ?? activeSessionId} direction="older"
                  preload={!historyWindow && !historyLoading && status === "idle" && !find.snapshot.open ? timelineMessages : undefined}
                  edgeId={shownTimeline[0]?.id} hasMore={shownHasMore}
                  loading={historyWindow ? historyWindow.loadingOlder : historyLoadingOlder}
                  onLoad={historyWindow ? controller.historyWindow.loadOlder : loadOlderMessages} />
                <ToolMessageContext.Provider value={controller.replaceToolMessage}>
                  <DesktopTimelineMessages messages={pagedTimeline} activities={shownActivities} replySynced={replyAvailable !== null} refresh={controller.timelineRefresh} actionsEnabled={timelineActionsEnabled}
                    hasMore={shownHasMore} findMessageId={find.snapshot.hits[find.snapshot.active]?.messageId}
                    messageElementsRef={messageElementsRef} copiedMessageId={copiedMessageId}
                    onReply={replyTo} onEditInput={editInput} onRetry={retryTurn} onAbandon={abandonTurn} onCopied={handleCopiedMessage} onError={reportError} />
                  {historyWindow ? <HistoryBoundary direction="newer" edgeId={shownTimeline.at(-1)?.id}
                    hasMore loading={historyWindow.loadingNewer} onLoad={controller.historyWindow.loadNewer} /> : <>
                  <DesktopConversationMessages
                    messages={messages} status={status}
                    carryDayKey={timelineMessages.length
                      ? messageDayKey(timelineMessages[timelineMessages.length - 1].timestamp)
                      : undefined}
                    copiedMessageId={copiedMessageId} streamStore={streamStore}
                    messageElementsRef={messageElementsRef}
                    onCopied={handleCopiedMessage} onError={reportError}
                  />
                  <ReplyPreviews feed={replyFeed}>{items => items.map((activity) => <ReplyActivityView key={activity.handle}
                    activity={activity} committed={committed} inputStarts={inputStarts} refreshToken={refreshTokens.get(timelineSourceKey(activity))} processMessages={replyGroups.active.get(activity.handle)} toolResults={toolResults} inlineImages={inlineImages} onError={reportError} onStop={stopTurn} />)}</ReplyPreviews></>}
                </ToolMessageContext.Provider>
              </MessageRendererErrorBoundary>
            )}
            {!historyWindow && status === "submitted" && !replyActivities.some((activity) => activity.active) ? <ThinkingPlaceholder /> : null}
          </ConversationContent>
          <DesktopAutoScroll sessionId={activeSessionId} messages={messages} status={status} streamStore={streamStore}
            timelineMessages={timelineMessages} replyActivities={replyActivities} />
          {hasMessages ? <ThreadFind {...find} host={findHost} revision={`${timelineMessages.length}:${timelineMessages.at(-1)?.id ?? ""}`} /> : null}
          {hasMessages ? <MessageSelectionLayer sessionId={activeSessionId} /> : null}
          {hasMessages ? <MessageMenuHost /> : null}
          <NarrowReadingChrome sessionId={activeSessionId} />
          <ToggleKeepsPlace />
          <ReadingReturnButton generating={isGeneratingChatStatus(status)} inHistory={!!historyWindow}
            onReturn={() => { find.session.setOpen(false); controller.historyWindow.close(); }} />
          {hasMessages ? <SelectionQuote onQuote={editInput} /> : null}
          <SessionReadingMemory sessionId={activeSessionId} loading={historyLoading}
            ready={!historyWindow && timelineMessages.at(-1)?.session_id === activeSessionId
              ? `${timelineMessages.length}:${timelineMessages[0]?.id ?? ""}` : ""} />
          <TurnRail timeline={shownTimeline} revision={`${activeSessionId}:${messages.length}`} />
          <PluginUiSlot key={`stage:${activeSessionId ?? "new"}`} name="conversation.stage" sessionId={activeSessionId ?? undefined} quiet />
        </Conversation>

        <div ref={composerWrapRef} className={`composer-wrap ${!conversationLayout ? "home" : ""}`}>
          {status === "uploading" ? <p className="reply-unavailable" role="status">
            {controller.uploadPercent >= 100 ? "正在保存附件…" : `正在上传附件 ${controller.uploadPercent}%`}
          </p> : null}
          {activeSessionDeleted ? <p className="reply-unavailable" role="status">
            此会话已删除，内容只读保留。
            <button type="button" className="session-restore-button" disabled={restoringSessionIds.has(activeSessionId)}
              onClick={() => { void restoreSession(activeSessionId); }}>
              {restoringSessionIds.has(activeSessionId) ? "正在恢复…" : "恢复会话"}
            </button>
          </p> : null}
          {/* 输入框工具位的插件说明为什么现在不能发；处理入口在插件自己的工具里。 */}
          {chatReady && sendProblem ? <p className="chat-send-notice" id="chat-send-reason" role="status">{sendProblem}</p> : null}

          <SteerCards items={steers} onWithdraw={withdrawToDraft} />
          {/* 状态签挂在输入卡左上方：零高锚点，出现与淡出都不改变输入区高度。 */}
          <div className="composer-status-anchor">
            <ReplyPreviews feed={replyFeed}>{items => <ComposerStatsLine sessionId={activeSessionId} messages={timelineMessages}
              activities={items} connected={replyAvailable !== null} status={status} stopping={stopPending} />}</ReplyPreviews>
          </div>
          <DesktopComposer
            ref={composerApi}
            chatReady={chatReady} canSend={canSend} sendProblem={sendProblem} draftKey={draftKey} autoFocus={!conversationLayout && chatReady} fresh={!conversationLayout} status={status} stopPending={stopPending}
            replyTarget={replyTarget} onCancelReply={cancelReply}
            onSend={sendMessage} onSteer={steerMessage} onStop={stopTurn} scope={newChatScope}
          />
          {replyAvailable === false ? <p className="reply-unavailable" role="status">当前未加载回复插件</p> : null}
          {controller.reconnecting ? <p className="reply-unavailable connection-status" role="status">
            <i aria-hidden="true" />连接已断开，正在重新连接…
            <button type="button" onClick={retry}>立即重试</button>
          </p> : null}
          {/* 插件的状态提示；聊天连接断开时由上面的连接行统一说明，插件提示让位。 */}
          {controller.connectionLost ? null : <PluginUiSlot name="chat.notice" sessionId={activeSessionId ?? undefined} quiet />}
          {/* 已有消息（旧记录或先到的实时回复）时读取失败不占阅读区：正文保留，失败与重试放在输入框下的错误行。 */}
          {controller.historyFailure !== null && hasMessages ? <div className="error-line" role="alert">
            <span>没能读取这段对话的完整记录：{controller.historyFailure}</span>
            <MaterialButton variant="danger" onClick={controller.retryHistory}>重试</MaterialButton>
          </div> : null}
          {controller.pageOutdated ? <div className="update-line" role="status">
            <span className="update-line__body">
              <i className="update-line__dot" aria-hidden="true" />
              <span>部分界面资源未能加载，请保存草稿后刷新页面。</span>
            </span>
            <MaterialButton variant="tonal" onClick={() => window.location.reload()}>刷新页面</MaterialButton>
          </div> : controller.backendUpdatedCommit ? <div className="update-line" role="status">
            <span className="update-line__body">
              <i className="update-line__dot" aria-hidden="true" />
              <span>后端服务已更新至 {controller.backendUpdatedCommit.slice(0, 7)}。</span>
            </span>
            <MaterialButton variant="tonal" onClick={controller.dismissBackendUpdate}>知道了</MaterialButton>
          </div> : null}
          {error ? <div className="error-line" role="alert"><span>{error}</span>
            {controller.errorRetry ? <MaterialButton variant="danger" onClick={retry}>重试</MaterialButton> : null}
          </div> : null}
        </div>
      </section>
      </div>
    </main>
  );
}

function ReplyPreviews({ feed, children }: {
  feed: DesktopChatController["replyFeed"];
  children: (items: ReplyActivity[]) => React.ReactNode;
}) {
  return children(React.useSyncExternalStore(feed.subscribe, feed.read));
}

const NO_ACTIVITIES: ReplyActivity[] = [];

/** 时段问候只做一行小字；主标题保持"布置下一件事"的任务口吻。 */
function greetingFor(hour: number): string {
  if (hour < 5) return "夜深了";
  if (hour < 11) return "早上好";
  if (hour < 14) return "中午好";
  if (hour < 18) return "下午好";
  return "晚上好";
}

function DesktopEmptyState({ shellStatus, sendProblem, assistantName }: { shellStatus: string | null; sendProblem: string; assistantName: string }) {
  return <ConversationEmptyState className="home-state">
    {shellStatus === "needs_setup" ? <div className="model-connection-state">
      <span>对话尚未就绪</span><h1>请完成所需配置</h1>
      <p>绑定 Codex、OpenCode 或自己的 API Key 后，就可以在这里直接对话。</p>
      <a href="/#models">连接模型</a>
    </div> : shellStatus === "unavailable" ? <div className="model-connection-state">
      <span>对话暂不可用</span><h1>尚未连接到聊天服务</h1>
      <p>服务可能正在启动、已停用或启动失败。连接恢复后，这个页面会自动更新。</p>
      <a href="/">查看管理面板</a>
    </div> : shellStatus === "starting" ? <div className="model-connection-state">
      <span>正在启动</span><h1>{assistantName} 正在准备对话</h1>
      <p>这个页面会自动恢复，不需要切换端口或刷新浏览器。</p>
      <a href="/#models">查看模型设置</a>
    </div> : shellStatus === null ? (
      <div className="home-state__ready">
        <strong>正在连接</strong>
        <span>稍等，工作区马上就绪</span>
      </div>
    ) : sendProblem ? (
      <div className="home-state__ready"><strong>准备对话</strong><span>下方会说明还差什么；你可以先写下想说的话</span></div>
    ) : (
      <div className="home-hero">
        <p className="home-hero__greeting">{greetingFor(new Date().getHours())}</p>
        <h1 className="home-hero__title">布置下一件事</h1>
      </div>
    )}
  </ConversationEmptyState>;
}

class MessageRendererErrorBoundary extends React.Component<
  { children: React.ReactNode },
  { error: Error | null }
> {
  state: { error: Error | null } = { error: null };

  static getDerivedStateFromError(error: Error) {
    return { error };
  }

  componentDidCatch(error: Error, info: React.ErrorInfo) {
    hostLink()?.telemetry?.captureError(error, { action: "chat.message.render" });
    console.error("消息渲染器加载失败", error, info.componentStack);
  }

  render() {
    if (this.state.error) {
      return <div className="message-row message-renderer-error" role="alert">
        <span>消息渲染器加载失败</span>
        <button type="button" onClick={() => window.location.reload()}>重新加载页面</button>
      </div>;
    }
    return this.props.children;
  }
}

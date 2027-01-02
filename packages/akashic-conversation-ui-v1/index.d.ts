export type { WebUsageEvent } from "@akashic/web-ui-v1";
import type { WebTelemetry } from "@akashic/web-ui-v1";
import type { ReactNode } from "react";
import type { ComposerSuggestion, ToolIconSpec, ToolTaskSummary, WorkbenchIntentStatus } from "@akashic/chat-ui-v1";

export interface TimelineAttachment {
  artifact_id: string;
  kind: "file" | "image";
  filename: string | null;
  media_type: string | null;
  size_bytes: number;
  sha256: string;
}

export type TimelinePart =
  | { kind: "text" | "artifact_ref" | "reply_ref"; value: string }
  | { kind: "tool_call"; binding_id: string; name: string; owner?: string; icon?: ToolIconSpec; label?: string; task_summary?: ToolTaskSummary; arguments: Record<string, unknown> }
  | { kind: "context.notice"; value: { text: string } }
  | { kind: "history.provenance" | "history.transcript" | "history.record" | "history.turn_input"; archive: unknown }
  | { kind: string; display: "unavailable" | "hidden" }
  // owner 声明的思考过程：宿主只按通用思考行展示 text，不解读 owner 的 kind 与字段。
  | { kind: string; display: "thinking"; text: string | null }
  | { kind: string; display: "data"; value: unknown; rendered?: unknown }
  | OwnerPart;

// owner 经 message.display 公开的内部部件（例如压缩边界）：宿主不解读字段，交给认领该 kind 的 message.part 插槽。
export type OwnerPart = { kind: string; display: "part"; value: unknown };

export type TimelineBody =
  | { kind: "input"; parts: TimelinePart[] }
  | { kind: "output"; parts: TimelinePart[]; finish: "continue" | "complete" | "quiet"; truncated?: boolean }
  | { kind: "tool_result"; truncated?: boolean; parts: TimelinePart[]; call_ref: { message_id: string; part_index: number }; outcome: "success" | "denied" | "error" | "interrupted" }
  | { kind: "control"; action: "pause" | "resume" | "abandon" | "failure"; through_seq: number; reason: string | null };

/** 两端共用的展示合同；不把正文类型当作作者身份。 */
export interface TimelineMessage {
  id: string;
  session_id: string;
  seq: number;
  timestamp: string;
  author: string;
  /** 服务端按 ADR 0145 派生的出处；页面只读它，不比较作者字符串。 */
  actor: TimelineActor;
  source: string;
  attachments: TimelineAttachment[];
  body: TimelineBody;
  metadata: Record<string, unknown>;
}

export type TimelineActor = "user" | "model" | "tool" | "host" | "automation";

export type ComposerFile = { filename?: string; mediaType?: string; url?: string; sizeBytes?: number };

export type SuggestSigil = "/" | "@" | "$";

/** 外部对话面（如 Herdr）传入的轻量补全数据源，复用宿主原生建议浮层与键盘导航。 */
export interface SurfaceSuggestProvider {
  readonly id: string;
  readonly label: string;
  readonly sigils: readonly SuggestSigil[];
  readonly prefix: SuggestSigil;
  readonly empty: string;
  readonly keepOpenOnMatch?: boolean;
  load(query: string): Promise<readonly ComposerSuggestion[]>;
}

export interface SurfaceTurnAnchor {
  readonly id: string;
  readonly label: string;
}

/** Optional for adapters built against earlier hosts. After waiting, recheck
 * the signal and cursor, then merge with the latest live state. */
export interface HistoryRequest {
  readonly signal: AbortSignal;
  waitForCommit(signal?: AbortSignal): Promise<void>;
}

export interface ConversationSurfaceState {
  /** Adapter-namespaced identity; never interpreted as a Core session ID. */
  readonly id: string;
  readonly messages: TimelineMessage[];
  readonly busy: boolean;
  readonly stopping?: boolean;
  readonly canSend: boolean;
  readonly sendProblem?: string;
  readonly waiting?: string;
  readonly error?: string;
  readonly title: string;
  readonly subtitle?: string;
  readonly navigation?: ReactNode;
  readonly headerActions?: ReactNode;
  readonly emptyState?: ReactNode;
  readonly tools?: ReactNode;
  readonly afterMessages?: ReactNode;
  /** 输入框上方统一状态/审批/队列托盘，由宿主 useComposerClearance 自动预留底部安全距。 */
  readonly aboveComposer?: ReactNode;
  /** 展开工具摘要时由会话提供方获取详情并替换对应消息。 */
  readonly loadToolResult?: (message: TimelineMessage) => Promise<void>;
  /** 预读历史时保持当前阅读位置。 */
  readonly hasOlder?: boolean;
  readonly loadingOlder?: boolean;
  readonly onLoadOlder?: (request?: HistoryRequest) => Promise<void>;
  /** 右侧极简轮次标尺（Turn Ruler）。 */
  readonly turns?: readonly SurfaceTurnAnchor[];
  /** 对话内查找栏开关（⌘F）。 */
  readonly findOpen?: boolean;
  readonly onCloseFind?: () => void;
  /** 外部对话面的补全源（如 Codex `$skill`、`/` 命令、`@file`），复用宿主原生建议浮层。 */
  readonly suggestProviders?: readonly SurfaceSuggestProvider[];
  readonly attachmentAccept?: string;
  readonly attachmentMaxBytes?: number;
  /** 只接管当前会话认可的 Markdown 图片和图片链接。其余地址交给浏览器，URL 由提供方管理。 */
  readonly markdownImages?: {
    readonly resolve: (source: string) => string | null;
    readonly load: (path: string) => Promise<string>;
    readonly open: (url: string) => void;
  };
  readonly renderAttachment?: (attachment: TimelineAttachment) => ReactNode;
  readonly send: (text: string, files: ComposerFile[]) => Promise<string | undefined>;
  readonly onSteer?: (text: string) => Promise<boolean>;
  readonly stop?: () => void;
}

/** 聊天到宿主：会话、遮罩、底栏与标题行动作激活、工具区意图。 */
export interface ChatHostLink {
  readonly telemetry?: WebTelemetry;
  /** 空间切换或工作台覆盖聊天时，挂载不变但应暂停阅读计时。 */
  onChatVisibility?(listener: (visible: boolean) => void): () => void;
  activateRailAction(id: string): void;
  activateHeaderAction(id: string): void;
  activateSpace?(id: string, geometry?: unknown): void;
  reportSession(sessionId: string | null): void;
  reportOverlay(open: boolean): void;
  requestIntent(name: string, session: string, payload: unknown): Promise<WorkbenchIntentStatus>;
}

/** 宿主到聊天：外壳与工具区的状态只经这里进入聊天；入参来自宿主，聊天自行校验形状。 */
export interface ChatHandle {
  setRailActions(actions: unknown): void;
  setHeaderActions(actions: unknown): void;
  setWorkbenchIntents(names: unknown): void;
  setSpaces?(snapshot: unknown): void;
  setAssistantName?(name: unknown): void;
  quote(quote: unknown): void;
  shown(): void;
  // 标题行上某个宿主动作的按钮；紧凑外壳里动作收进「⋯」菜单时给菜单按钮。宿主收起面板后把焦点还给它。
  headerActionTarget(id: string): HTMLElement | null;
}

export interface MountedChat extends ChatHandle {
  dispose(): void;
}

export interface ConversationFactories {
  "conversation.content.v1": React.ComponentType<{ state: ConversationSurfaceState }>;
}

declare module "@akashic/web-ui-v1" {
  interface WebFactories extends ConversationFactories {}
}

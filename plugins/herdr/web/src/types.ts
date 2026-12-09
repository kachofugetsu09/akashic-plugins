/** Herdr 空间前端类型定义：与后端快照、对话项、审批卡片与 Shell 空间契约对齐。 */
import type { WebUiDisposer } from "@akashic/web-ui-v1";

export interface SpaceStatus {
  alert?: boolean;
  live?: boolean;
  summary?: string;
}

export interface SpaceItem {
  readonly id: string;
  readonly label: string;
  readonly route: string;
  readonly iconSvg: string;
  readonly alert?: boolean;
  readonly live?: boolean;
  readonly summary?: string;
}

export interface SpaceRect {
  readonly left: number;
  readonly top: number;
  readonly width: number;
  readonly height: number;
}

export interface SpaceTransitionGeometry {
  readonly heroRect?: SpaceRect;
  readonly tileRect?: SpaceRect;
}

export interface SpacesSnapshot {
  readonly activeId: string;
  readonly items: readonly SpaceItem[];
}

export interface SpacesControl {
  snapshot(): SpacesSnapshot;
  subscribe(listener: () => void): WebUiDisposer;
  activate(id: string, geometry?: SpaceTransitionGeometry): void;
}

export interface RailActionLike {
  readonly id: string;
  readonly label: string;
  readonly iconSvg: string;
  readonly onActivate: () => void;
}

export interface HarnessModelOption {
  readonly id: string;
  readonly label: string;
  readonly note: string;
  readonly efforts?: readonly string[];
  readonly default_effort?: string;
}

export interface ModelCatalog {
  readonly state: "ready" | "missing" | "login_required" | "unavailable" | "unsupported";
  readonly models: readonly HarnessModelOption[];
}

export interface HarnessDescriptor {
  readonly id: string;
  readonly label: string;
  readonly short: string;
  readonly models: readonly HarnessModelOption[];
  readonly efforts: readonly string[];
  readonly supports_worktree: boolean;
}

export interface HerdrSessionMeta {
  readonly pane_id: string;
  readonly tab_id: string;
  readonly workspace_id: string;
  readonly title: string;
  readonly cwd: string;
  readonly agent: string;
  readonly agent_name: string;
  readonly agent_status: "idle" | "working" | "blocked" | "done" | "unknown" | string;
  readonly agent_session?: { agent?: string; kind?: string; value?: string } | null;
  readonly exited: boolean;
  readonly model?: string;
  readonly effort?: string;
}

export interface HerdrProjectMeta {
  readonly workspace_id: string;
  readonly label: string;
  readonly cwd: string;
  readonly branch: string;
  readonly active: boolean;
  readonly sessions: readonly HerdrSessionMeta[];
}

export interface HerdrMachineMeta {
  readonly id: string;
  readonly label: string;
  readonly transport: "local" | "ssh";
  readonly ssh_target: string;
  readonly session: string;
  readonly online: boolean;
  readonly error?: string;
  readonly projects: readonly HerdrProjectMeta[];
}

export interface FleetSnapshot {
  readonly machines: readonly HerdrMachineMeta[];
  readonly harnesses: readonly HarnessDescriptor[];
  readonly blocked_count: number;
  readonly working_count: number;
}

export interface ChatToolPayload {
  readonly id: string;
  readonly name: string;
  readonly summary: string;
  readonly input?: Record<string, unknown>;
  readonly diff?: string;
  readonly result?: string | null;
  readonly is_error?: boolean;
  readonly done?: boolean;
}

export interface ChatItem {
  readonly id: string;
  readonly kind: "user" | "assistant" | "thinking" | "tool" | "notice";
  readonly text?: string;
  readonly images?: readonly string[];
  readonly tool?: ChatToolPayload;
  readonly time?: string;
}

export interface ApprovalOption {
  readonly number: number;
  readonly label: string;
  readonly selected: boolean;
  readonly checked: boolean | null;
}

export interface BlockedApproval {
  readonly kind: "choice" | "checkbox" | "raw";
  readonly question: string;
  readonly context: string;
  readonly options: readonly ApprovalOption[];
  readonly hints: string;
  readonly cursor: number;
  readonly fingerprint?: string;
}

export interface SessionSettings {
  readonly model?: string;
  readonly model_label?: string;
  readonly effort?: string;
  readonly cwd?: string;
  readonly git_branch?: string;
}

export interface ChatResponse {
  readonly pane: HerdrSessionMeta;
  readonly agent: string;
  readonly status: string;
  readonly transcript_path: string | null;
  readonly offset: number;
  readonly size: number;
  readonly reset?: boolean;
  readonly items: readonly ChatItem[];
  readonly approval: BlockedApproval | null;
  readonly settings?: SessionSettings;
}

export interface DirListResponse {
  readonly path: string;
  readonly parent: string;
  readonly dirs: readonly string[];
}

export interface UploadedImage {
  readonly path: string;
  readonly machine_id: string;
  readonly name: string;
  readonly previewUrl: string;
}

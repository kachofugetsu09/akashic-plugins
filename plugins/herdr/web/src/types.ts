/** Herdr 空间前端类型定义：与后端快照、尾优先增量对话、审批风控与 Shell 空间契约对齐。 */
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

export type CodexSpeed = "default" | "fast" | "ultrafast";

export interface HarnessModelOption {
  readonly id: string;
  readonly label: string;
  readonly note: string;
  readonly efforts?: readonly string[];
  readonly speeds?: readonly CodexSpeed[];
  readonly default_effort?: string;
  readonly context_window?: number;
  readonly vision?: boolean;
}

export interface ModelCatalog {
  readonly state: "ready" | "missing" | "login_required" | "unavailable" | "unsupported";
  readonly models: readonly HarnessModelOption[];
}

export interface PermissionModeOption {
  readonly id: string;
  readonly label: string;
  readonly desc: string;
  readonly flag?: string;
  readonly tone?: "default" | "plan" | "warn" | "danger";
}

export interface HarnessDescriptor {
  readonly id: string;
  readonly label: string;
  readonly short: string;
  readonly models: readonly HarnessModelOption[];
  readonly efforts: readonly string[];
  readonly supports_worktree: boolean;
  readonly default_permission?: string;
  readonly permission_modes?: readonly PermissionModeOption[];
}

export interface PendingModelSwitch {
  readonly model: string;
  readonly effort: string;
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
  readonly speed?: CodexSpeed;
  readonly pinned?: boolean;
  readonly muted?: boolean;
  readonly archived?: boolean;
  readonly sleeping?: boolean;
  readonly last_active_ms?: number;
  readonly permission?: string;
  readonly pending_model?: PendingModelSwitch | null;
  readonly pending_permission?: string | null;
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
  readonly archived_count?: number;
  readonly recent_dirs?: Record<string, readonly string[]>;
  readonly worktree_prefs?: Record<string, { enabled?: boolean; branch?: string }>;
}

export interface ToolDiffStats {
  readonly added: number;
  readonly removed: number;
  readonly files?: readonly string[];
}

export interface ToolTaskSummaryPayload {
  readonly kind?: "task";
  readonly title: string;
  readonly status?: "running" | "done" | "error";
  readonly tags?: readonly string[];
  readonly detail?: string;
  readonly preview?: string;
  readonly state?: { readonly label: string; readonly tone: "live" | "done" | "error" | "idle" };
  readonly steps?: number;
  readonly duration_ms?: number;
  readonly summary?: string;
  readonly tools?: readonly { readonly name: string; readonly count: number }[];
}

export interface ToolVisualPayload {
  readonly id: string;
  readonly title: string;
  readonly summary?: string;
}

export interface ToolDesignPayload {
  readonly session: string;
  readonly document_id: string;
  readonly view: "canvas" | "preview";
}

export interface HerdrCapabilities {
  readonly visuals: boolean;
  readonly design: boolean;
  readonly codex_speed_switch?: boolean;
}

export interface HerdrVisualDocument {
  readonly id: string;
  readonly title: string;
  readonly summary: string;
  readonly html: string;
  readonly machine_id?: string;
  readonly pane_id?: string;
  readonly created_at?: string;
  readonly size_bytes?: number;
}

export interface ChatToolPayload {
  readonly id: string;
  readonly name: string;
  readonly summary: string;
  readonly input?: Record<string, unknown>;
  readonly diff?: string;
  readonly diff_stats?: ToolDiffStats;
  readonly task_summary?: ToolTaskSummaryPayload;
  readonly visual?: ToolVisualPayload;
  readonly design?: ToolDesignPayload;
  readonly result?: string | null;
  readonly is_error?: boolean;
  readonly done?: boolean;
}

export interface ChatItem {
  readonly history_gap?: boolean;
  readonly orphan?: boolean;
  readonly call_offset?: number;
  readonly result_offset?: number;
  readonly detail?: readonly [number, number];
  readonly steps?: readonly [number, number, number, string];
  readonly step_count?: number;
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
  readonly is_always?: boolean;
  readonly blocked_by_danger?: boolean;
  readonly allows_text?: boolean;
}

export interface BlockedApproval {
  readonly kind: "choice" | "checkbox" | "choices" | "confirm" | "agy_approval" | "raw";
  readonly question: string;
  readonly context: string;
  readonly options: readonly ApprovalOption[];
  readonly hints: string;
  readonly cursor: number;
  readonly fingerprint?: string;
  readonly dangerous?: boolean;
  readonly danger_reason?: string;
  readonly multi_select?: boolean;
}

export interface SessionSettings {
  readonly model?: string;
  readonly model_label?: string;
  readonly effort?: string;
  readonly speed?: CodexSpeed;
  readonly cwd?: string;
  readonly git_branch?: string;
  readonly permission?: string;
}

export interface ChatResponse {
  readonly cursor?: string;
  readonly pane: HerdrSessionMeta;
  readonly agent: string;
  readonly status: string;
  readonly transcript_path: string | null;
  readonly offset: number;
  readonly start_offset?: number;
  readonly end_offset?: number;
  readonly has_older?: boolean;
  readonly size: number;
  readonly reset?: boolean;
  readonly items: readonly ChatItem[];
  readonly approval: BlockedApproval | null;
  readonly settings?: SessionSettings;
  readonly pending_model?: PendingModelSwitch | null;
  readonly pending_permission?: string | null;
}

export interface DirEntry {
  readonly name: string;
  readonly is_git_repo?: boolean;
  readonly git_branch?: string;
}

export interface DirListResponse {
  readonly path: string;
  readonly parent: string;
  readonly dirs: readonly string[];
  readonly entries?: readonly DirEntry[];
  readonly is_git_repo?: boolean;
  readonly git_branch?: string;
}

export interface CommandItem {
  readonly name: string;
  readonly sigil: "$" | "/";
  readonly description: string;
  readonly source: string;
  readonly kind?: string;
}

export interface FileEntry {
  readonly path: string;
  readonly name: string;
  readonly is_dir?: boolean;
}

export interface SearchHit {
  readonly machine_id: string;
  readonly machine_label: string;
  readonly workspace_id: string;
  readonly project_label: string;
  readonly pane_id: string;
  readonly title: string;
  readonly agent: string;
  readonly snippet: string;
  readonly match_field: "title" | "content" | "project";
}

export interface PrInfo {
  readonly number: number;
  readonly title: string;
  readonly state: string;
  readonly url: string;
  readonly head_ref?: string;
  readonly checks?: "pass" | "fail" | "pending" | "none" | string;
}

export interface ArchivedSessionItem {
  readonly key: string;
  readonly machine_id: string;
  readonly pane_id: string;
  readonly title: string;
  readonly agent: string;
  readonly cwd: string;
  readonly archived_at?: number;
}

export interface UploadedImage {
  readonly path: string;
  readonly machine_id: string;
  readonly name: string;
  readonly previewUrl: string;
}

export interface WorkspaceEntry {
  readonly name: string;
  readonly path: string;
  readonly kind: "directory" | "file";
  readonly size: number;
  readonly mtime_ms: number;
}

export interface WorkspaceTreeResponse {
  readonly root: string;
  readonly dir: string;
  readonly parent: string | null;
  readonly truncated?: boolean;
  readonly total?: number;
  readonly entries: readonly WorkspaceEntry[];
}

export interface WorkspaceFileResponse {
  readonly path: string;
  readonly name: string;
  readonly size: number;
  readonly mtime_ms: number;
  readonly mime: string;
  readonly is_binary: boolean;
  readonly is_image: boolean;
  readonly is_markdown: boolean;
  readonly truncated: boolean;
  readonly text: string;
}

export interface GitChangedFile {
  readonly path: string;
  readonly status: string;
  readonly untracked?: boolean;
  readonly added: number | null;
  readonly removed: number | null;
}

export interface GitCommitSummary {
  readonly sha: string;
  readonly short: string;
  readonly subject: string;
  readonly time: string;
  readonly author: string;
}

export interface GitStatusResponse {
  readonly is_git_repo: boolean;
  readonly toplevel: string;
  readonly branch: string;
  readonly scope: string;
  readonly files: readonly GitChangedFile[];
  readonly commits: readonly GitCommitSummary[];
  readonly total_added: number;
  readonly total_removed: number;
  readonly total_files?: number;
  readonly truncated?: boolean;
}

export interface GitDiffResponse {
  readonly path: string;
  readonly commit: string;
  readonly patch: string;
  readonly is_binary?: boolean;
  readonly truncated: boolean;
}

export interface ScreenReadResponse {
  readonly text: string;
  readonly format?: "text" | "ansi";
  readonly revision?: number;
  readonly truncated?: boolean;
}

/** Herdr 前端 API 客户端：封装尾优先分页、逐窗格 WS、命令/文件补全、全文搜索、PR 与侧栏持久化操作。 */
import type { WebHostContextV1 } from "@akashic/web-ui-v1";
import type {
  ArchivedSessionItem,
  ChatItem,
  ChatResponse,
  CodexSpeed,
  CommandItem,
  DirListResponse,
  FileEntry,
  FleetSnapshot,
  GitDiffResponse,
  GitStatusResponse,
  HerdrCapabilities,
  HerdrVisualDocument,
  ModelCatalog,
  PrInfo,
  ScreenReadResponse,
  SearchHit,
  WorkspaceFileResponse,
  WorkspaceTreeResponse,
} from "./types";

/** 仅识别机器上的图片路径。网站根路径、网络地址和内嵌图片仍按原来的 Markdown 语义处理。 */
export function machineImagePath(source: string): string | null {
  if (!/^(?:~|\/(?:tmp|home|Users|root))\//u.test(source)) return null;
  let path: string;
  try {
    path = decodeURIComponent(source.split(/[?#]/u, 1)[0]);
  } catch (error) {
    if (error instanceof URIError) return null;
    throw error;
  }
  return /\.(?:png|jpe?g|webp|gif|bmp)$/iu.test(path) ? path : null;
}

const BASE = "/api/dashboard/herdr";

export interface CreateSessionPayload {
  machine_id: string;
  workspace_id?: string;
  cwd?: string;
  worktree_branch?: string;
  agent_kind: string;
  model?: string;
  effort?: string;
  speed?: CodexSpeed;
  permission?: string;
  title?: string;
  prompt?: string;
  image_paths?: string[];
}

export interface CreateSessionResult {
  machine_id: string;
  workspace_id: string;
  pane_id: string;
  agent: string;
  agent_name: string;
  blocked_on_start: boolean;
}

export interface MachineUpsertPayload {
  id: string;
  label: string;
  transport: "local" | "ssh";
  ssh_target: string;
  session: string;
}

export class HerdrApi {
  private readonly blobCache = new Map<string, Promise<string>>();
  private readonly createdUrls: string[] = [];
  private disposed = false;

  constructor(private readonly ctx: WebHostContextV1) {}

  private async json<T>(path: string, init?: { method?: string; body?: unknown; signal?: AbortSignal }): Promise<T> {
    const res = await this.ctx.http.request(`${BASE}${path}`, {
      method: init?.method ?? "GET",
      signal: init?.signal,
      headers: init?.body !== undefined ? { "Content-Type": "application/json" } : undefined,
      body: init?.body !== undefined ? JSON.stringify(init.body) : undefined,
    });
    if (!res.ok) {
      let msg = `${res.status}`;
      try {
        const err = (await res.json()) as { detail?: string };
        if (err.detail) msg = err.detail;
      } catch {
        // 保持状态码兜底
      }
      const error = new Error(msg) as Error & { status?: number };
      error.status = res.status;
      throw error;
    }
    return (await res.json()) as T;
  }

  fleet(refresh = false, signal?: AbortSignal): Promise<FleetSnapshot> {
    return this.json(`/fleet${refresh ? "?refresh=1" : ""}`, { signal });
  }

  capabilities(): Promise<HerdrCapabilities> {
    return this.json("/capabilities");
  }

  readVisual(visualId: string): Promise<HerdrVisualDocument> {
    return this.json(`/visuals/${encodeURIComponent(visualId)}`);
  }

  publishHtmlToDesign(
    machineId: string,
    paneId: string,
    cwd: string,
    path: string,
    title = "",
    importLayers = false,
  ): Promise<{ ok: boolean; session: string; document?: { id: string; name: string }; view?: string }> {
    return this.json("/design/publish-html", {
      method: "POST",
      body: { machine_id: machineId, pane_id: paneId, cwd, path, title, import_layers: importLayers },
    });
  }

  /** 仅放行 /api/dashboard/design/ 路径，重写到归属 herdr 模块的 /api/dashboard/herdr/design/ 代理路由（通过 Core owner 校验）。 */
  async designRequest(
    path: string,
    init: { method: string; headers?: [string, string][]; body?: ArrayBuffer | null },
  ): Promise<{ status: number; headers: [string, string][]; body: ArrayBuffer }> {
    const designPrefix = "/api/dashboard/design/";
    if (!path.startsWith(designPrefix)) {
      throw new Error("设计编辑器只能请求 /api/dashboard/design/ 接口");
    }
    const herdrPath = `${BASE}/design/${path.slice(designPrefix.length)}`;
    const headers: Record<string, string> = {};
    for (const [k, v] of init.headers ?? []) headers[k] = v;
    const res = await this.ctx.http.request(herdrPath, {
      method: init.method,
      headers,
      body: init.body ?? undefined,
    });
    return {
      status: res.status,
      headers: [...res.headers.entries()],
      body: await res.arrayBuffer(),
    };
  }

  designLiveWsUrl(session: string): string {
    return this.ctx.http.webSocketUrl(`${BASE}/design/live?${new URLSearchParams({ session }).toString()}`);
  }

  models(machineId: string, kind: string, refresh = false): Promise<ModelCatalog> {
    const query = new URLSearchParams({ machine_id: machineId, kind });
    if (refresh) query.set("refresh", "1");
    return this.json(`/models?${query}`);
  }

  upsertMachine(payload: MachineUpsertPayload): Promise<unknown> {
    return this.json("/machines", { method: "POST", body: payload });
  }

  removeMachine(machineId: string): Promise<unknown> {
    return this.json(`/machines/${encodeURIComponent(machineId)}`, { method: "DELETE" });
  }

  listDirs(machineId: string, path = ""): Promise<DirListResponse> {
    const q = new URLSearchParams({ machine_id: machineId, path });
    return this.json(`/dirs?${q.toString()}`);
  }

  mkdir(machineId: string, parent: string, name: string): Promise<{ path: string }> {
    return this.json("/dirs", { method: "POST", body: { machine_id: machineId, parent, name } });
  }

  createProject(machineId: string, cwd: string, label = ""): Promise<unknown> {
    return this.json("/projects", { method: "POST", body: { machine_id: machineId, cwd, label } });
  }

  createSession(payload: CreateSessionPayload): Promise<CreateSessionResult> {
    return this.json("/sessions", { method: "POST", body: payload });
  }

  closeSession(machineId: string, paneId: string): Promise<unknown> {
    const q = new URLSearchParams({ machine_id: machineId, pane_id: paneId });
    return this.json(`/sessions?${q.toString()}`, { method: "DELETE" });
  }

  /** 增量拉取（since offset）。 */
  chat(machineId: string, paneId: string, offset = 0, cursor = ""): Promise<ChatResponse> {
    const q = new URLSearchParams({ machine_id: machineId, pane_id: paneId, offset: String(offset), mode: "since", compact: "true", cursor });
    return this.json(`/chat?${q.toString()}`);
  }

  async chatDetail(machineId: string, paneId: string, row: ChatItem, through: number, cursor = ""): Promise<readonly ChatItem[]> {
    const q = new URLSearchParams({ machine_id: machineId, pane_id: paneId, compact: "true", mode: "tail" });
    if (row.steps) {
      const [before, limit, expand, stamp] = row.steps;
      q.set("cursor", stamp);
      q.set("before", String(before));
      q.set("limit", String(limit));
      q.set("expand", String(expand));
    } else if (row.detail) {
      q.set("through", String(through));
      q.set("cursor", cursor);
      q.set("offset", String(row.detail[0]));
      q.set("before", String(row.detail[1]));
      q.set("item", row.id);
    } else throw new Error("工具记录已变化");
    const { items } = await this.json<Pick<ChatResponse, "items">>(`/chat?${q.toString()}`);
    if (!items.length || (row.detail && items[0].id !== row.id)) throw new Error("工具记录已变化");
    return items;
  }

  /** 尾优先打开：按用户提问对齐字节游标，折叠大输出。 */
  chatTail(machineId: string, paneId: string, limit = 60): Promise<ChatResponse> {
    const q = new URLSearchParams({ machine_id: machineId, pane_id: paneId, mode: "tail", compact: "true", limit: String(limit) });
    return this.json(`/chat?${q.toString()}`);
  }

  /** 向上分页加载更早对话（before = 当前窗口 start_offset）。 */
  chatOlder(machineId: string, paneId: string, before: number, through: number, cursor = "", limit = 120, signal?: AbortSignal): Promise<ChatResponse> {
    const q = new URLSearchParams({
      machine_id: machineId,
      pane_id: paneId,
      mode: "tail", compact: "true",
      before: String(before), through: String(through), cursor,
      limit: String(limit),
    });
    return this.json(`/chat?${q.toString()}`, { signal });
  }

  screen(machineId: string, paneId: string, lines = 160, fmt: "text" | "ansi" = "text"): Promise<ScreenReadResponse> {
    const q = new URLSearchParams({ machine_id: machineId, pane_id: paneId, lines: String(lines), fmt });
    return this.json(`/screen?${q.toString()}`);
  }

  workspaceTree(machineId: string, cwd: string, dir = "", hidden = false): Promise<WorkspaceTreeResponse> {
    const q = new URLSearchParams({ machine_id: machineId, cwd, dir, ...(hidden ? { hidden: "1" } : {}) });
    return this.json(`/workspace/tree?${q.toString()}`);
  }

  workspaceFile(machineId: string, cwd: string, path: string, maxBytes = 262_144, commit = ""): Promise<WorkspaceFileResponse> {
    const q = new URLSearchParams({
      machine_id: machineId,
      cwd,
      path,
      max_bytes: String(maxBytes),
      ...(commit ? { commit } : {}),
    });
    return this.json(`/workspace/file?${q.toString()}`);
  }

  workspaceRawUrl(machineId: string, cwd: string, path: string): string {
    const q = new URLSearchParams({ machine_id: machineId, cwd, path });
    return `${BASE}/workspace/raw?${q.toString()}`;
  }

  /** 读取工作区光栅图片 Blob（由调用方负责创建与 revoke Object URL，避免跨文件/跨会话内存泄漏与旧图缓存）。 */
  async fetchWorkspaceImageBlob(machineId: string, cwd: string, path: string, signal?: AbortSignal): Promise<Blob> {
    const res = await this.ctx.http.request(this.workspaceRawUrl(machineId, cwd, path), {
      method: "GET",
      signal,
    });
    if (!res.ok) {
      let msg = `读取图片失败 (${res.status})`;
      try {
        const err = (await res.json()) as { detail?: string };
        if (err.detail) msg = err.detail;
      } catch {
        // 忽略非 JSON 错误体
      }
      throw new Error(msg);
    }
    return await res.blob();
  }

  gitStatus(machineId: string, cwd: string, scope = "wt"): Promise<GitStatusResponse> {
    const q = new URLSearchParams({ machine_id: machineId, cwd, scope });
    return this.json(`/workspace/git-status?${q.toString()}`);
  }

  gitDiff(machineId: string, cwd: string, path = "", commit = ""): Promise<GitDiffResponse> {
    const q = new URLSearchParams({
      machine_id: machineId,
      cwd,
      ...(path ? { path } : {}),
      ...(commit ? { commit } : {}),
    });
    return this.json(`/workspace/git-diff?${q.toString()}`);
  }

  createShellPane(
    machineId: string,
    workspaceId: string,
    cwd: string,
    label = "",
  ): Promise<{ machine_id: string; workspace_id: string; pane_id: string; title: string }> {
    return this.json("/terminal/create", {
      method: "POST",
      body: { machine_id: machineId, workspace_id: workspaceId, cwd, label },
    });
  }

  sendTerminalInput(machineId: string, paneId: string, text: string, enter = true): Promise<{ ok: boolean }> {
    return this.json("/terminal/input", {
      method: "POST",
      body: { machine_id: machineId, pane_id: paneId, text, enter },
    });
  }

  setSessionModel(
    machineId: string,
    paneId: string,
    model: string,
    effort: string,
  ): Promise<{ model: string; effort: string; queued?: boolean }> {
    return this.json("/session-model", {
      method: "POST",
      body: { machine_id: machineId, pane_id: paneId, model, effort },
    });
  }

  setPermissionMode(
    machineId: string,
    paneId: string,
    permission: string,
  ): Promise<{ permission: string; requested_permission?: string; queued?: boolean; applied?: boolean; effective?: string; note?: string }> {
    return this.json("/permission-mode", {
      method: "POST",
      body: { machine_id: machineId, pane_id: paneId, permission },
    });
  }

  compactSession(machineId: string, paneId: string): Promise<{ ok: boolean }> {
    return this.json("/compact", {
      method: "POST",
      body: { machine_id: machineId, pane_id: paneId },
    });
  }

  restartSession(machineId: string, paneId: string, speed?: CodexSpeed): Promise<{ pane_id?: string; ok?: boolean; speed?: CodexSpeed }> {
    return this.json("/restart", {
      method: "POST",
      body: { machine_id: machineId, pane_id: paneId, speed },
    });
  }

  commands(machineId: string, agent: string, cwd = "", kind = "all"): Promise<{ commands: readonly CommandItem[] }> {
    const q = new URLSearchParams({ machine_id: machineId, agent, cwd, kind });
    return this.json(`/commands?${q.toString()}`);
  }

  files(machineId: string, cwd: string, query = "", limit = 40): Promise<{ files: readonly FileEntry[] }> {
    const q = new URLSearchParams({ machine_id: machineId, cwd, q: query, limit: String(limit) });
    return this.json(`/files?${q.toString()}`);
  }

  search(query: string): Promise<{ hits: readonly SearchHit[] }> {
    const q = new URLSearchParams({ q: query });
    return this.json(`/search?${q.toString()}`);
  }

  prs(machineId: string, cwd: string): Promise<{ prs: readonly PrInfo[] }> {
    const q = new URLSearchParams({ machine_id: machineId, cwd });
    return this.json(`/prs?${q.toString()}`);
  }

  setPin(machineId: string, paneId: string, pinned: boolean): Promise<{ pinned: boolean }> {
    return this.json("/pins", { method: "POST", body: { machine_id: machineId, pane_id: paneId, pinned } });
  }

  setMute(machineId: string, paneId: string, muted: boolean): Promise<{ muted: boolean }> {
    return this.json("/mutes", { method: "POST", body: { machine_id: machineId, pane_id: paneId, muted } });
  }

  renameSession(machineId: string, paneId: string, title: string): Promise<{ title: string }> {
    return this.json("/rename", { method: "POST", body: { machine_id: machineId, pane_id: paneId, title } });
  }

  archiveSession(machineId: string, paneId: string, archived: boolean): Promise<{ archived: boolean }> {
    return this.json("/archive", { method: "POST", body: { machine_id: machineId, pane_id: paneId, archived } });
  }

  listArchived(): Promise<{ items: readonly ArchivedSessionItem[] }> {
    return this.json("/archive");
  }

  sendPrompt(machineId: string, paneId: string, text: string, imagePaths?: string[]): Promise<unknown> {
    return this.json("/prompt", {
      method: "POST",
      body: { machine_id: machineId, pane_id: paneId, text, image_paths: imagePaths ?? [] },
    });
  }

  answer(
    machineId: string,
    paneId: string,
    body: { option?: number; options?: number[]; text?: string; cancel?: boolean; expected_fingerprint?: string },
  ): Promise<unknown> {
    return this.json("/answer", { method: "POST", body: { machine_id: machineId, pane_id: paneId, ...body } });
  }

  sendKeys(machineId: string, paneId: string, keys: string[]): Promise<unknown> {
    return this.json("/keys", { method: "POST", body: { machine_id: machineId, pane_id: paneId, keys } });
  }

  async uploadImage(machineId: string, file: File): Promise<{ path: string; machine_id: string; bytes: number }> {
    const q = new URLSearchParams({ machine_id: machineId, filename: file.name || "image.png" });
    const res = await this.ctx.http.request(`${BASE}/upload?${q.toString()}`, {
      method: "POST",
      headers: { "Content-Type": file.type || "application/octet-stream" },
      body: await file.arrayBuffer(),
    });
    if (!res.ok) {
      let msg = `上传失败 (${res.status})`;
      try {
        const err = (await res.json()) as { detail?: string };
        if (err.detail) msg = err.detail;
      } catch {
        // 忽略非 JSON 错误体
      }
      throw new Error(msg);
    }
    return (await res.json()) as { path: string; machine_id: string; bytes: number };
  }

  fileUrl(machineId: string, path: string): string {
    const q = new URLSearchParams({ machine_id: machineId, path });
    return `${BASE}/file?${q.toString()}`;
  }

  /** 经 ctx.http.request 携带宿主契约头读取本地/远端图片，生成可安全渲染的 Blob URL。 */
  loadImageUrl(machineId: string, path: string): Promise<string> {
    if (path.startsWith("data:image/")) return Promise.resolve(path);
    const key = `${machineId}\0${path}`;
    const cached = this.blobCache.get(key);
    if (cached) return cached;
    const task = (async () => {
      const res = await this.ctx.http.request(this.fileUrl(machineId, path), { method: "GET" });
      if (!res.ok) throw new Error(`读取图片失败 (${res.status})`);
      const blob = await res.blob();
      const url = URL.createObjectURL(blob);
      if (this.disposed) {
        URL.revokeObjectURL(url);
        throw new Error("插件已卸载");
      }
      this.createdUrls.push(url);
      return url;
    })().catch((err) => {
      this.blobCache.delete(key);
      throw err;
    });
    this.blobCache.set(key, task);
    return task;
  }

  dispose(): void {
    this.disposed = true;
    for (const url of this.createdUrls) URL.revokeObjectURL(url);
    this.createdUrls.length = 0;
    this.blobCache.clear();
  }

  eventsUrl(): string {
    return this.ctx.http.webSocketUrl(`${BASE}/events`);
  }

  chatWsUrl(machineId: string, paneId: string, offset = 0, cursor = ""): string {
    const q = new URLSearchParams({
      machine_id: machineId,
      pane_id: paneId,
      from_offset: String(Math.max(0, offset)), compact: "true", cursor,
    });
    return this.ctx.http.webSocketUrl(`${BASE}/chat-ws?${q.toString()}`);
  }
}

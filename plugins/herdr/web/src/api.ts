/** Herdr 前端 API 客户端：封装 HTTP、图片上传回显与 WebSocket 实时事件订阅。 */
import type { WebHostContextV1 } from "@akashic/web-ui-v1";
import type { ChatResponse, DirListResponse, FleetSnapshot, ModelCatalog } from "./types";

const BASE = "/api/dashboard/herdr";

export interface CreateSessionPayload {
  machine_id: string;
  workspace_id?: string;
  cwd?: string;
  worktree_branch?: string;
  agent_kind: string;
  model?: string;
  effort?: string;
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

  private async json<T>(path: string, init?: { method?: string; body?: unknown }): Promise<T> {
    const res = await this.ctx.http.request(`${BASE}${path}`, {
      method: init?.method ?? "GET",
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

  fleet(refresh = false): Promise<FleetSnapshot> {
    return this.json(`/fleet${refresh ? "?refresh=1" : ""}`);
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

  chat(machineId: string, paneId: string, offset = 0): Promise<ChatResponse> {
    const q = new URLSearchParams({ machine_id: machineId, pane_id: paneId, offset: String(offset) });
    return this.json(`/chat?${q.toString()}`);
  }

  screen(machineId: string, paneId: string, lines = 120): Promise<{ text: string }> {
    const q = new URLSearchParams({ machine_id: machineId, pane_id: paneId, lines: String(lines) });
    return this.json(`/screen?${q.toString()}`);
  }

  setSessionModel(machineId: string, paneId: string, model: string, effort: string): Promise<{ model: string; effort: string }> {
    return this.json("/session-model", { method: "POST", body: { machine_id: machineId, pane_id: paneId, model, effort } });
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
    body: { option?: number; text?: string; cancel?: boolean; expected_fingerprint?: string },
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
}

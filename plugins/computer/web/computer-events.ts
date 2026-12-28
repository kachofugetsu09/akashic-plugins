// 浏览器面板唯一的状态来源：(重)连前用一次 HTTP 读取识别页面过期和接口错误，之后只收推送。
// 状态与光标共用一条只读流；命令（唤醒、重启、导航）仍走各自的入口。
import type { WebHostContextV1 } from "@akashic/web-ui-v1";
import type { Target } from "./panel-view";

export interface ComputerState {
  readonly noticeId: number;
  readonly active: boolean;
  readonly busy: boolean;
  readonly turns: readonly string[];
  readonly browser: { readonly state: string; readonly error: string };
  readonly targets: Target[];
  readonly control: boolean;
  /** 后端是否支持按标签细粒度的 operating 字段（用于兼容旧容器镜像）。 */
  readonly hasPerTabOperating: boolean;
}

const RUNTIME_STATES: readonly string[] = ["sleeping", "starting", "ready", "stopping", "failed"];
const RETRY_MS = 1000;

// 格式不对就整体拒绝，不渲染半截状态；新增的 operating/action/favicon 字段兼容旧镜像缺省。
function checkState(value: Partial<ComputerState>): ComputerState {
  if (!Number.isInteger(value.noticeId) || typeof value.active !== "boolean" || typeof value.busy !== "boolean"
    || !Array.isArray(value.turns) || value.turns.some(turn => typeof turn !== "string")
    || !RUNTIME_STATES.includes(value.browser?.state ?? "") || typeof value.browser?.error !== "string"
    || !Array.isArray(value.targets) || typeof value.control !== "boolean"
    || value.targets.some(target => typeof target.id !== "string" || typeof target.title !== "string"
      || typeof target.url !== "string" || typeof target.anonymous !== "boolean" || typeof target.front !== "boolean"
      || typeof target.agent !== "boolean" || (target.turn !== null && typeof target.turn !== "string")
      || (target.operating !== undefined && typeof target.operating !== "boolean")
      || (target.inFlight !== undefined && typeof target.inFlight !== "boolean")
      || (target.action !== undefined && typeof target.action !== "string")
      || (target.favicon !== undefined && typeof target.favicon !== "string")
      || (target.frozen !== undefined && typeof target.frozen !== "boolean")))
    throw new Error("Computer 状态回执无效");
  const hasPerTabOperating = value.targets.some(target => typeof target.operating === "boolean");
  const normalized = value.targets.map(target => ({
    ...target,
    operating: target.operating === true,
    inFlight: target.inFlight === undefined ? target.operating === true : target.inFlight === true,
    action: typeof target.action === "string" ? target.action : "",
    favicon: typeof target.favicon === "string" ? target.favicon : "",
    frozen: target.frozen === true,
  }));
  return { ...(value as ComputerState), targets: normalized, hasPerTabOperating };
}

function message(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

// GET 重绑只允许读新目录，不能沿用它建立事件或画面连接。
export function isStaleResponse(response: Response): boolean {
  return response.headers.get("X-Akashic-Web-Stale") === "1"
    || response.headers.get("X-Akashic-Web-Rebound") === "1";
}

export function isStaleError(error: unknown): boolean {
  return error instanceof Error && error.name === "WebCatalogStaleError";
}

/** 事件：state（完整快照）、cursor（光标原始回执）、error（读取失败，自动重试）、stale（页面过期，停止）。 */
export class ComputerEvents extends EventTarget {
  private latestCursor: object | null = null;
  private socket: WebSocket | null = null;
  private timer = 0;
  private closed = false;

  constructor(private readonly ctx: WebHostContextV1) {
    super();
    void this.open();
  }

  /** 最近一次光标回执；新建的光标层从这里补齐 Agent 最后的落点。 */
  get cursor(): unknown {
    return this.latestCursor;
  }

  /** 切换标签后清空本地缓存落点，避免重连时把上一个标签的光标重放到新页面。 */
  clearCursor() {
    this.latestCursor = null;
  }

  close() {
    this.closed = true;
    window.clearTimeout(this.timer);
    const socket = this.socket;
    this.socket = null;
    socket?.close();
  }

  private async open() {
    // 1. 握手前的 HTTP 读取：WebSocket 被拒时拿不到状态码和过期标记。
    let socket: WebSocket;
    try {
      const response = await this.ctx.http.request("/api/dashboard/computer/activity", { cache: "no-store" });
      if (this.closed) return;
      if (isStaleResponse(response)) { this.emit("stale", null); return; }
      if (!response.ok) { this.retry(`状态接口返回 ${response.status}`); return; }
      // 读取期间其他请求也可能使目录过期，构造 URL 时宿主会同步拒绝。
      socket = new WebSocket(this.ctx.http.webSocketUrl("/api/dashboard/computer/events"));
    } catch (error) {
      if (this.closed) return;
      if (isStaleError(error)) this.emit("stale", null);
      else this.retry(message(error));
      return;
    }
    // 2. 推送：首条是完整快照，之后只在变化时到达。
    this.socket = socket;
    socket.addEventListener("message", event => {
      if (this.socket !== socket) return;
      try {
        const value = JSON.parse(String(event.data)) as Partial<ComputerState> & { type?: string };
        if (value?.type === "cursor") { this.latestCursor = value; this.emit("cursor", value); }
        else if (value?.type === "state") this.emit("state", checkState(value));
        else throw new Error("Computer 状态回执无效");
      } catch (error) {
        this.socket = null;
        socket.close(1002, "Invalid Computer event");
        this.retry(message(error));
      }
    });
    socket.addEventListener("close", () => {
      if (this.socket !== socket) return;
      this.socket = null;
      this.retry("状态连接中断");
    });
  }

  private retry(reason: string) {
    if (this.closed) return;
    this.emit("error", reason);
    window.clearTimeout(this.timer);
    this.timer = window.setTimeout(() => void this.open(), RETRY_MS);
  }

  private emit(type: string, detail: unknown) {
    this.dispatchEvent(new CustomEvent(type, { detail }));
  }
}

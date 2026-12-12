import { createUuid } from "./browser-uuid";

const RECONNECT_MAX_DELAY_MS = 30_000;
// 弱网下连接可能半开：socket.send 成功也不代表服务端收到。心跳发现死连接，发送以服务端确认为准，
// 超时换新连接用同一 request_id 重发（服务端按 provider message id 去重）。
const HEARTBEAT_INTERVAL_MS = 25_000;
const HEARTBEAT_TIMEOUT_MS = 10_000;

/** 连接任务被中断时等待/sleep 抛出的记号；外层 catch 识别后直接退出，不提示连接错误。 */
export const CONNECTION_ABORTED = Symbol("connection-aborted");

/** 可被 AbortSignal 中断的睡眠；中断时 reject 出 CONNECTION_ABORTED 记号。 */
export function sleepInterruptible(ms: number, signal: AbortSignal | undefined): Promise<void> {
  return new Promise((resolve, reject) => {
    if (signal?.aborted) { reject(CONNECTION_ABORTED); return; }
    const onAbort = () => {
      window.clearTimeout(timer);
      reject(CONNECTION_ABORTED);
    };
    const timer = window.setTimeout(() => {
      signal?.removeEventListener("abort", onAbort);
      resolve();
    }, ms);
    signal?.addEventListener("abort", onAbort, { once: true });
  });
}

/**
 * 原生重连退避驱动，等价原 Schedule.exponential(1s) 封顶 30s、jitteredWith(0..1)、
 * intersect(recurs(12))：第 n 次基础延迟 min(1000*2^n, 封顶) 再乘 [0,1) 随机抖动；
 * 成功 12 次后第 13 次立即 reject；reset 把计数归零。
 */
function createReconnectScheduler(maxDelayMs: number, signal: AbortSignal): { reset(): void; next(): Promise<void> } {
  let attempts = 0;
  return {
    reset(): void { attempts = 0; },
    next(): Promise<void> {
      const attempt = attempts;
      if (attempt >= 12) return Promise.reject(new Error("重连次数已用尽"));
      attempts = attempt + 1;
      const base = Math.min(1000 * 2 ** attempt, maxDelayMs);
      return sleepInterruptible(base * Math.random(), signal);
    },
  };
}

interface ConnectionEvents {
  socket(socket: WebSocket): void;
  open(socket: WebSocket, probe: () => void): void;
  message(socket: WebSocket, event: MessageEvent): void;
  release(socket: WebSocket, probe: (() => void) | null): void;
  close(event: CloseEvent): void;
  exhausted(): void;
}

/** 同一代连接共享心跳、重连预算和取消信号。业务事件交给会话控制器。 */
export async function runConnection(first: WebSocket, signal: AbortSignal, events: ConnectionEvents): Promise<void> {
  const reconnect = createReconnectScheduler(RECONNECT_MAX_DELAY_MS, signal);
  let socket = first;
  try {
    while (true) {
      const current = socket;
      let openedAt: number | null = null;
      let heartbeat: number | undefined;
      let probeTimer: number | undefined;
      let probe: (() => void) | null = null;
      let event: CloseEvent;
      try {
        // 等待关闭事件：正常 close、心跳超时合成事件或被中断，三者只有一个兑现。
        event = await new Promise<CloseEvent>((resolve, reject) => {
          const onAbort = () => reject(CONNECTION_ABORTED);
          signal.addEventListener("abort", onAbort, { once: true });
          const finish = (closeEvent: CloseEvent) => {
            signal.removeEventListener("abort", onAbort);
            resolve(closeEvent);
          };
          // 任何入站帧都证明连接活着；ping 超时不等浏览器的关闭握手，直接按断线进入重连。
          probe = () => {
            if (current.readyState !== WebSocket.OPEN || probeTimer !== undefined) return;
            current.send(JSON.stringify({ type: "ping", request_id: createUuid() }));
            probeTimer = window.setTimeout(() => {
              console.warn("[chat-ui] ws heartbeat timeout");
              finish(new CloseEvent("close", { code: 4000, reason: "heartbeat timeout" }));
            }, HEARTBEAT_TIMEOUT_MS);
          };
          current.onmessage = (event) => {
            if (signal.aborted) return;
            window.clearTimeout(probeTimer);
            probeTimer = undefined;
            events.message(current, event);
          };
          current.onopen = () => {
            if (signal.aborted) return;
            openedAt = performance.now();
            heartbeat = window.setInterval(() => probe?.(), HEARTBEAT_INTERVAL_MS);
            events.open(current, probe!);
          };
          current.onerror = () => current.close();
          current.onclose = (closeEvent) => {
            // 短连仍属于同一次中断，不能凭握手成功刷新退避和预算。
            if (openedAt !== null && performance.now() - openedAt >= RECONNECT_MAX_DELAY_MS) {
              reconnect.reset();
            }
            finish(closeEvent);
          };
        });
      } finally {
        // 对应原 Effect.ensuring：关闭事件返回与连接任务被中断，两种结束都执行且只执行一次。
        current.onmessage = current.onopen = current.onerror = current.onclose = null;
        window.clearInterval(heartbeat);
        window.clearTimeout(probeTimer);
        events.release(current, probe);
        current.close(1000, "connection released");
      }
      console.warn("[chat-ui] ws close", { code: event.code, reason: event.reason });
      events.close(event);
      await reconnect.next();
      // 退避结束后 abort 可能刚好落在微任务间隙：建 socket 前再核一次,避免给已撤销的一代接出活连接。
      if (signal.aborted) return;
      socket = new WebSocket(first.url);
      events.socket(socket);
    }
  } catch (error) {
    // 中断记号：连接已被 closeConnection 撤销，对应原 Fiber.interrupt——不走 catchAll，不提示错误。
    if (error === CONNECTION_ABORTED) return;
    events.exhausted();
  }
}

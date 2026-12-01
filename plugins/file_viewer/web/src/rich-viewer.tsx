import { useEffect, useRef, useState } from "react";
import { currentTheme, subscribeTheme, type WebHostContextV1 } from "@akashic/web-ui-v1";
import {
  READER_CHANNEL,
  type DocumentAnchor,
  type DocumentFormat,
  type QuoteAnchorPayload,
  type QuoteImagePayload,
  type ReaderFromFrame,
  type ReaderToFrame,
} from "../viewer/contract";

const FRAME_URL = "/file_viewer/assets/viewer.html";
const RETRY_MS = 3000;
const RAW_CACHE_MAX_ENTRIES = 4;
const RAW_CACHE_MAX_BYTES = 32 * 1024 * 1024;

// 轻量富文档字节 LRU：切会话来回看不同 PDF/Office 时配合 ETag/304 免重复下载；postMessage 转移所有权前 slice 拷贝一份。
type RawCacheEntry = { data: ArrayBuffer; etag: string | null };
const rawDocCache = new Map<string, RawCacheEntry>();
let rawDocCacheBytes = 0;

function rawCacheKey(session: string, path: string, format: DocumentFormat): string {
  return path.startsWith("/") ? `${path}\0${format}` : `${session}\0${path}\0${format}`;
}

function readRawCache(key: string): RawCacheEntry | null {
  const hit = rawDocCache.get(key);
  if (!hit) return null;
  rawDocCache.delete(key);
  rawDocCache.set(key, hit);
  return hit;
}

function writeRawCache(key: string, data: ArrayBuffer, etag: string | null): void {
  if (data.byteLength > RAW_CACHE_MAX_BYTES) return;
  const prev = rawDocCache.get(key);
  if (prev) {
    rawDocCacheBytes -= prev.data.byteLength;
    rawDocCache.delete(key);
  }
  while (rawDocCache.size >= RAW_CACHE_MAX_ENTRIES || rawDocCacheBytes + data.byteLength > RAW_CACHE_MAX_BYTES) {
    const oldestKey = rawDocCache.keys().next().value;
    if (oldestKey === undefined) break;
    const oldest = rawDocCache.get(oldestKey);
    rawDocCache.delete(oldestKey);
    if (oldest) rawDocCacheBytes -= oldest.data.byteLength;
  }
  rawDocCache.set(key, { data, etag });
  rawDocCacheBytes += data.byteLength;
}

export type LiveOpenEvent = {
  type: "open";
  turn: string;
  path: string;
  page?: number;
  line?: number;
  sheet?: string;
  search?: string;
  note?: string;
};

/** 标签回报给后端的当前视图：self 的 file_viewer.state 读的就是它。 */
export type LiveView = { mode: "browse" | "read"; path: string };

/** 维持到后端 /api/dashboard/file_viewer/live 的会话级 WebSocket：收打开、定位与回目录指令，回报当前视图。 */
export class ReaderLiveLink {
  private socket: WebSocket | null = null;
  private timer = 0;
  private session: string | null = null;
  private view: LiveView | null = null;

  constructor(
    private readonly ctx: WebHostContextV1,
    private readonly onOpenEvent: (event: LiveOpenEvent) => void,
    private readonly onCloseEvent: () => void
  ) {}

  // 视图变了就回报；没连上时记着，连上后补发。
  report(view: LiveView): void {
    if (this.view && this.view.mode === view.mode && this.view.path === view.path) return;
    this.view = view;
    this.sendView();
  }

  private sendView(): void {
    const socket = this.socket;
    if (!this.view || !socket || socket.readyState !== WebSocket.OPEN) return;
    socket.send(JSON.stringify({ type: "view", ...this.view }));
  }

  connectSession(session: string | null): void {
    if (session === this.session && this.socket) return;
    this.close();
    this.session = session;
    if (session) this.connect();
  }

  close(): void {
    window.clearTimeout(this.timer);
    const s = this.socket;
    this.socket = null;
    s?.close();
  }

  private connect(): void {
    const session = this.session;
    if (!session) return;
    let socket: WebSocket;
    try {
      const url = this.ctx.http.webSocketUrl(
        `/api/dashboard/file_viewer/live?${new URLSearchParams({ session })}`
      );
      socket = new WebSocket(url);
    } catch {
      return;
    }
    this.socket = socket;
    socket.addEventListener("open", () => {
      if (this.socket === socket) this.sendView();
    });
    socket.addEventListener("message", (event) => {
      if (this.socket !== socket) return;
      try {
        const parsed = JSON.parse(String(event.data)) as LiveOpenEvent | { type: "close" };
        if (parsed && parsed.type === "open" && typeof parsed.path === "string" && parsed.path) {
          this.onOpenEvent(parsed);
        } else if (parsed && parsed.type === "close") {
          this.onCloseEvent();
        }
      } catch {
        // 忽略非法消息
      }
    });
    socket.addEventListener("close", () => {
      if (this.socket !== socket) return;
      this.socket = null;
      this.timer = window.setTimeout(() => this.connect(), RETRY_MS);
    });
  }
}

type RichDocumentFrameProps = {
  ctx: WebHostContextV1;
  session: string;
  path: string;
  format: DocumentFormat;
  anchor: DocumentAnchor | null;
  anchorNonce: number;
  onQuote: (source: string, text: string, extra?: { image?: QuoteImagePayload; anchor?: QuoteAnchorPayload }) => void;
  onStateChange: (statusText: string) => void;
  onPositionChange?: (position: DocumentAnchor) => void;
};

function resolveTheme(): "light" | "dark" {
  return currentTheme().colorScheme === "dark" ? "dark" : "light";
}

export function RichDocumentFrame({
  ctx,
  session,
  path,
  format,
  anchor,
  anchorNonce,
  onQuote,
  onStateChange,
  onPositionChange,
}: RichDocumentFrameProps) {
  const frameRef = useRef<HTMLIFrameElement | null>(null);
  const readyRef = useRef(false);
  const loadedKeyRef = useRef("");
  const loadedCacheKeyRef = useRef("");
  const latestAnchorRef = useRef<DocumentAnchor | null>(anchor);
  latestAnchorRef.current = anchor;
  const activeSessionRef = useRef(session);
  activeSessionRef.current = session;
  const pendingOpenRef = useRef<{ path: string; format: DocumentFormat; data: ArrayBuffer } | null>(null);
  const [error, setError] = useState<string>("");
  const [loading, setLoading] = useState<boolean>(true);

  const onQuoteRef = useRef(onQuote);
  onQuoteRef.current = onQuote;
  const onStateRef = useRef(onStateChange);
  onStateRef.current = onStateChange;
  const onPositionRef = useRef(onPositionChange);
  onPositionRef.current = onPositionChange;

  const postToFrame = (message: ReaderToFrame, transfer?: Transferable[]) => {
    const win = frameRef.current?.contentWindow;
    if (!win) return;
    if (transfer && transfer.length > 0) {
      win.postMessage(message, window.location.origin, transfer);
    } else {
      win.postMessage(message, window.location.origin);
    }
  };

  // 监听 iframe 回传事件与宿主明暗主题切换
  useEffect(() => {
    const onMessage = (event: MessageEvent) => {
      if (event.origin !== window.location.origin) return;
      if (event.source !== frameRef.current?.contentWindow) return;
      const msg = event.data as ReaderFromFrame | null;
      if (!msg || typeof msg !== "object" || msg.channel !== READER_CHANNEL) return;
      if (msg.type === "ready") {
        readyRef.current = true;
        const pending = pendingOpenRef.current;
        if (pending) {
          pendingOpenRef.current = null;
          postToFrame(
            {
              channel: READER_CHANNEL,
              type: "open",
              path: pending.path,
              format: pending.format,
              data: pending.data,
              theme: resolveTheme(),
              anchor: latestAnchorRef.current ?? undefined,
            },
            [pending.data]
          );
        }
      } else if (msg.type === "quote") {
        if (typeof msg.source === "string" && typeof msg.text === "string" && loadedKeyRef.current.startsWith(`${activeSessionRef.current}\0`)) {
          onQuoteRef.current(msg.source, msg.text, { image: msg.image, anchor: msg.anchor });
        }
      } else if (msg.type === "state") {
        if (msg.sheet) {
          onStateRef.current(`工作表 · ${msg.sheet}`);
          onPositionRef.current?.({ sheet: msg.sheet });
        } else if (msg.page && msg.totalPages) {
          onStateRef.current(`第 ${msg.page} / ${msg.totalPages} 页`);
          onPositionRef.current?.({ page: msg.page });
        }
      } else if (msg.type === "error") {
        if (typeof msg.message === "string") setError(msg.message);
      }
    };
    window.addEventListener("message", onMessage);
    const stopTheme = subscribeTheme(() => {
      if (readyRef.current) {
        postToFrame({ channel: READER_CHANNEL, type: "theme", theme: resolveTheme() });
      }
    });
    return () => {
      window.removeEventListener("message", onMessage);
      stopTheme();
    };
  }, []);

  // 拉取二进制文档并传给同源 iframe；同一文件跨会话复用当前 iframe，不同文件优先命中轻量 ArrayBuffer LRU。
  useEffect(() => {
    let cancelled = false;
    const abort = new AbortController();
    const docKey = `${session}\0${path}`;
    const cacheKey = rawCacheKey(session, path, format);

    if (loadedCacheKeyRef.current === cacheKey && readyRef.current) {
      loadedKeyRef.current = docKey;
      setLoading(false);
      setError("");
      return () => { cancelled = true; abort.abort(); };
    }

    const deliver = (buffer: ArrayBuffer) => {
      if (cancelled) return;
      loadedKeyRef.current = docKey;
      loadedCacheKeyRef.current = cacheKey;
      setLoading(false);
      const copy = buffer.slice(0);
      const payload = { path, format, data: copy };
      if (readyRef.current) {
        postToFrame(
          {
            channel: READER_CHANNEL,
            type: "open",
            path: payload.path,
            format: payload.format,
            data: payload.data,
            theme: resolveTheme(),
            anchor: latestAnchorRef.current ?? undefined,
          },
          [payload.data]
        );
      } else {
        pendingOpenRef.current = payload;
      }
    };

    setError("");
    pendingOpenRef.current = null;
    const cached = readRawCache(cacheKey);
    if (!cached) {
      setLoading(true);
      loadedKeyRef.current = "";
      loadedCacheKeyRef.current = "";
    }

    const url = `/api/dashboard/file_viewer/raw?${new URLSearchParams({
      session,
      path,
      download: "false",
    })}`;
    const headers: Record<string, string> = {};
    if (cached?.etag) headers["If-None-Match"] = cached.etag;

    void ctx.http
      .request(url, { method: "GET", headers, signal: abort.signal })
      .then(async (response) => {
        if (response.status === 304 && cached) {
          return { buffer: cached.data, etag: cached.etag };
        }
        if (!response.ok) {
          const text = await response.text().catch(() => "");
          throw new Error(text || `读取失败 (${response.status})`);
        }
        const etag = response.headers.get("etag");
        return { buffer: await response.arrayBuffer(), etag };
      })
      .then(({ buffer, etag }) => {
        if (cancelled) return;
        writeRawCache(cacheKey, buffer, etag);
        deliver(buffer);
      })
      .catch((err) => {
        if (cancelled || abort.signal.aborted) return;
        setLoading(false);
        setError(err instanceof Error ? err.message : String(err));
      });

    return () => {
      cancelled = true;
      abort.abort();
    };
  }, [ctx, format, path, session]);

  // 同一文件上的后续定位跳转（Agent 或引用再次定位时零重载瞬跳）
  useEffect(() => {
    if (!anchor || anchorNonce === 0) return;
    if (!readyRef.current || loadedKeyRef.current !== `${session}\0${path}`) return;
    postToFrame({ channel: READER_CHANNEL, type: "jump", anchor });
  }, [anchor, anchorNonce, path, session]);

  return (
    <div className="md-rich-viewer">
      {loading && <div className="md-rich-overlay">正在加载文档…</div>}
      {error && <div className="md-rich-overlay is-error">{error}</div>}
      <iframe
        ref={frameRef}
        src={FRAME_URL}
        title={`阅读器 · ${path}`}
        className="md-rich-iframe"
      />
    </div>
  );
}

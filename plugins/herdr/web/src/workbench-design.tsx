import type { HerdrApi } from "./api";
import { useCallback, useEffect, useRef, useState } from "react";
import { currentTheme, subscribeTheme } from "@akashic/web-ui-v1";

const DESIGN_CHANNEL = "akashic.design.v1";
const DESIGN_FRAME_URL = "/design/assets/editor.html";
export const DESIGN_RETRY_MS = 3000;

export function herdrDesignSessionId(machineId: string, paneId: string): string {
  const mid = (machineId || "local").trim() || "local";
  const pid = (paneId || "default").trim() || "default";
  return `herdr:${mid}:${pid}`;
}

export function DesignTabIcon() {
  return (
    <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.65" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <path d="M15.707 21.293a1 1 0 0 1-1.414 0l-1.586-1.586a1 1 0 0 1 0-1.414l5.586-5.586a1 1 0 0 1 1.414 0l1.586 1.586a1 1 0 0 1 0 1.414z" />
      <path d="m18 13-1.375-6.874a1 1 0 0 0-.746-.776L3.235 2.028a1 1 0 0 0-1.207 1.207L5.35 15.879a1 1 0 0 0 .776.746L13 18" />
      <path d="m2.3 2.3 7.286 7.286" />
      <circle cx="11" cy="11" r="2" />
    </svg>
  );
}

export type DesignLiveEvent =
  | { type: "agent"; turn: string; document: string; view: "canvas" | "preview" }
  | { type: "changed"; document: string; revision: number }
  | { type: "resync" };

export interface QueuedDesignEvent {
  readonly seq: number;
  readonly event: DesignLiveEvent;
}

/** 复用 Akashic Design 插件的同源画布 iframe（/design/assets/editor.html）与实时协同协议。 */
export function DesignTabPanel({
  api,
  designSession,
  active,
  enabled,
  liveEvents,
}: {
  api: HerdrApi;
  designSession: string;
  active: boolean;
  enabled: boolean;
  liveEvents: readonly QueuedDesignEvent[];
}) {
  const hostRef = useRef<HTMLDivElement>(null);
  const frameRef = useRef<HTMLIFrameElement | null>(null);
  const readyRef = useRef(false);
  const queuedRef = useRef<Record<string, unknown>[]>([]);
  const lastSeqRef = useRef(0);
  const activeRef = useRef(active);
  activeRef.current = active;
  const sessionRef = useRef(designSession);
  sessionRef.current = designSession;
  const [started, setStarted] = useState(false);

  const postToFrame = useCallback((message: Record<string, unknown>, transfer: Transferable[] = [], targetFrame?: HTMLIFrameElement) => {
    const frame = targetFrame ?? frameRef.current;
    if (targetFrame && frameRef.current !== targetFrame) return;
    if (!readyRef.current) {
      if (frame && (message.type === "agent" || message.type === "changed")) {
        queuedRef.current.push(message);
      }
      return;
    }
    frame?.contentWindow?.postMessage({ channel: DESIGN_CHANNEL, ...message }, location.origin, transfer);
  }, []);

  useEffect(() => {
    if (enabled && active && !started) setStarted(true);
  }, [active, enabled, started]);

  // 首次可见才挂载编辑器 iframe，卸载时彻底释放；异步请求回包严格绑定到发起请求的 iframe 实例。
  useEffect(() => {
    const host = hostRef.current;
    if (!enabled || !started || !host) return;
    readyRef.current = false;

    const frame = document.createElement("iframe");
    frame.className = "herdr-design-frame";
    frame.title = "设计编辑器";
    frame.src = DESIGN_FRAME_URL;
    frameRef.current = frame;
    host.replaceChildren(frame);

    const onFrameMessage = (event: MessageEvent<Record<string, unknown>>) => {
      if (frameRef.current !== frame || event.source !== frame.contentWindow || event.origin !== location.origin) return;
      const data = event.data;
      if (!data || data.channel !== DESIGN_CHANNEL) return;
      if (data.type === "ready") {
        readyRef.current = true;
        postToFrame({
          type: "init",
          session: sessionRef.current,
          dark: currentTheme().colorScheme === "dark",
          active: activeRef.current,
        }, [], frame);
        const pending = queuedRef.current;
        queuedRef.current = [];
        for (const msg of pending) postToFrame(msg, [], frame);
      } else if (data.type === "request" && typeof data.id === "number" && typeof data.path === "string" && typeof data.method === "string") {
        const reqId = data.id;
        const headers = Array.isArray(data.headers) ? (data.headers as [string, string][]) : [];
        const body = data.body instanceof ArrayBuffer ? data.body : null;
        void api
          .designRequest(data.path, { method: data.method, headers, body })
          .then((reply) => postToFrame({ type: "response", id: reqId, ...reply }, [reply.body], frame))
          .catch((err) =>
            postToFrame({
              type: "response",
              id: reqId,
              error: err instanceof Error ? err.message : String(err),
            }, [], frame),
          );
      }
    };

    window.addEventListener("message", onFrameMessage);
    const stopTheme = subscribeTheme(() => {
      postToFrame({ type: "theme", dark: currentTheme().colorScheme === "dark" }, [], frame);
    });

    return () => {
      stopTheme();
      window.removeEventListener("message", onFrameMessage);
      readyRef.current = false;
      queuedRef.current = [];
      if (frameRef.current === frame) frameRef.current = null;
      host.replaceChildren();
    };
  }, [api, enabled, postToFrame, started]);

  useEffect(() => {
    if (!started) return;
    postToFrame({ type: "active", active });
  }, [active, postToFrame, started]);

  const lastAppliedSessionRef = useRef(designSession);
  useEffect(() => {
    if (!started) {
      lastAppliedSessionRef.current = designSession;
      return;
    }
    if (lastAppliedSessionRef.current === designSession) return;
    lastAppliedSessionRef.current = designSession;
    queuedRef.current = [];
    postToFrame({ type: "session", session: designSession });
  }, [designSession, postToFrame, started]);

  useEffect(() => {
    const fresh = liveEvents.filter((item) => item.seq > lastSeqRef.current);
    if (!fresh.length) return;
    lastSeqRef.current = fresh[fresh.length - 1].seq;
    for (const item of fresh) {
      const msg = item.event;
      if (msg.type === "agent") {
        if (!started) {
          queuedRef.current.push({ type: "agent", document: msg.document, view: msg.view });
          setStarted(true);
        } else {
          postToFrame({ type: "agent", document: msg.document, view: msg.view });
        }
      } else if (started) {
        postToFrame(msg as unknown as Record<string, unknown>);
      }
    }
  }, [liveEvents, postToFrame, started]);

  if (!enabled) {
    return (
      <div className="herdr-design-empty">
        <p className="herdr-wb-state">Design 插件未启用，启用后可在此与本机/远端 Agent 协同编辑设计画布与网页原型。</p>
      </div>
    );
  }

  return <div ref={hostRef} className="herdr-design-panel" />;
}

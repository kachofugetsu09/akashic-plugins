/** Herdr 纸墨对话阅读区：结构化渲染消息、思考/工具/Diff 折叠步、图片回显、内联审批卡与低频原始屏幕抽屉。 */
import { useEffect, useRef, useState } from "react";
import type { HerdrApi } from "./api";
import type { BlockedApproval, ChatItem } from "./types";

function renderProseBlocks(text: string) {
  const blocks: Array<{ type: "code" | "text"; lang?: string; content: string }> = [];
  const re = /```([a-zA-Z0-9_-]*)\n([\s\S]*?)```/g;
  let last = 0;
  let m: RegExpExecArray | null;
  while ((m = re.exec(text)) !== null) {
    if (m.index > last) blocks.push({ type: "text", content: text.slice(last, m.index) });
    blocks.push({ type: "code", lang: m[1] || "", content: m[2] });
    last = m.index + m[0].length;
  }
  if (last < text.length) blocks.push({ type: "text", content: text.slice(last) });

  return blocks.map((b, idx) => {
    if (b.type === "code") {
      return (
        <pre key={idx} className="herdr-code-block">
          {b.lang && <span className="herdr-code-lang">{b.lang}</span>}
          <code>{b.content}</code>
        </pre>
      );
    }
    return (
      <div key={idx} className="herdr-prose-chunk">
        {b.content.split(/\n{2,}/).map((para, pIdx) => (
          <p key={pIdx}>{para}</p>
        ))}
      </div>
    );
  });
}

function cleanUserDisplayText(raw: string): string {
  return raw
    .split("\n")
    .filter((line) => !line.trim().startsWith("附件图片路径:"))
    .join("\n")
    .trim();
}

function HerdrImage({
  api,
  machineId,
  path,
  onOpen,
}: {
  api: HerdrApi;
  machineId: string;
  path: string;
  onOpen: (url: string) => void;
}) {
  const [url, setUrl] = useState<string>("");
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    let alive = true;
    setFailed(false);
    api
      .loadImageUrl(machineId, path)
      .then((u) => {
        if (alive) setUrl(u);
      })
      .catch(() => {
        if (alive) setFailed(true);
      });
    return () => {
      alive = false;
    };
  }, [api, machineId, path]);
  if (failed) return <span className="herdr-img-placeholder">图片不可用</span>;
  if (!url) return <span className="herdr-img-placeholder">载入图片…</span>;
  return (
    <button type="button" className="herdr-msg-img-btn" onClick={() => onOpen(url)}>
      <img src={url} alt={path} />
    </button>
  );
}

function DiffOrPre({ content }: { content: string }) {
  const lines = content.split("\n");
  const looksDiff = lines.some((l) => l.startsWith("@@") || l.startsWith("+++") || l.startsWith("---"));
  if (!looksDiff) {
    return <pre className="herdr-tool-pre">{content}</pre>;
  }
  return (
    <pre className="herdr-tool-pre is-diff">
      {lines.map((line, i) => {
        const cls = line.startsWith("+") && !line.startsWith("+++")
          ? "is-add"
          : line.startsWith("-") && !line.startsWith("---")
            ? "is-del"
            : line.startsWith("@@")
              ? "is-hunk"
              : "";
        return (
          <span key={i} className={`herdr-diff-line ${cls}`}>
            {line}
            {"\n"}
          </span>
        );
      })}
    </pre>
  );
}

function ToolRow({ item }: { item: ChatItem }) {
  const [open, setOpen] = useState(false);
  const tool = item.tool;
  if (!tool) return null;
  const inputText = tool.input && Object.keys(tool.input).length > 0 ? JSON.stringify(tool.input, null, 2) : "";
  return (
    <div className={`herdr-step${tool.is_error ? " is-error" : ""}`}>
      <button type="button" className="herdr-step-head" onClick={() => setOpen((v) => !v)} aria-expanded={open}>
        <span className="herdr-step-kind">{tool.name || "tool"}</span>
        <span className="herdr-step-summary">{tool.summary || (tool.done ? "已完成" : "执行中…")}</span>
        <span className="herdr-step-caret" aria-hidden="true">{open ? "▾" : "▸"}</span>
      </button>
      {open && (
        <div className="herdr-step-body">
          {inputText && <DiffOrPre content={inputText} />}
          {tool.result && (
            <div className="herdr-step-result">
              <span className="herdr-step-result-label">{tool.is_error ? "错误输出" : "返回结果"}</span>
              <DiffOrPre content={tool.result} />
            </div>
          )}
        </div>
      )}
    </div>
  );
}

function ThinkingRow({ item }: { item: ChatItem }) {
  const [open, setOpen] = useState(false);
  const body = item.text || "";
  const preview = body.replace(/\s+/g, " ").slice(0, 84);
  return (
    <div className="herdr-step is-thinking">
      <button type="button" className="herdr-step-head" onClick={() => setOpen((v) => !v)} aria-expanded={open}>
        <span className="herdr-step-kind">思考</span>
        <span className="herdr-step-summary">{preview}{body.length > 84 ? "…" : ""}</span>
        <span className="herdr-step-caret" aria-hidden="true">{open ? "▾" : "▸"}</span>
      </button>
      {open && <div className="herdr-step-body herdr-thinking-body">{body}</div>}
    </div>
  );
}

function ApprovalCard({
  approval,
  busy,
  onAnswer,
}: {
  approval: BlockedApproval;
  busy: boolean;
  onAnswer: (body: { option?: number; text?: string; cancel?: boolean; expected_fingerprint?: string }) => Promise<void>;
}) {
  const [customText, setCustomText] = useState("");
  const freeformOpt = approval.options.find((o) => /(?:other|type|custom|输入|说明|补充)/i.test(o.label));
  const fp = approval.fingerprint;
  return (
    <section className="herdr-approval-card" aria-label="等待人工确认">
      <div className="herdr-approval-eyebrow">需要确认</div>
      <h3 className="herdr-approval-question">{approval.question}</h3>
      {approval.context && <pre className="herdr-approval-ctx">{approval.context}</pre>}
      <div className="herdr-approval-options">
        {approval.options.map((opt) => (
          <button
            key={opt.number}
            type="button"
            className={`herdr-approval-opt${opt.selected ? " is-default" : ""}`}
            disabled={busy}
            onClick={() => void onAnswer({ option: opt.number, expected_fingerprint: fp })}
          >
            <span className="herdr-approval-num">{opt.number}</span>
            <span>{opt.label}</span>
          </button>
        ))}
      </div>
      <div className="herdr-approval-custom">
        {freeformOpt && (
          <>
            <input
              value={customText}
              onChange={(e) => setCustomText(e.target.value)}
              placeholder={`输入“${freeformOpt.label}”说明后提交…`}
              onKeyDown={(e) => {
                if (e.key === "Enter" && customText.trim() && !busy) {
                  void onAnswer({ option: freeformOpt.number, text: customText.trim(), expected_fingerprint: fp });
                  setCustomText("");
                }
              }}
            />
            <button
              type="button"
              className="herdr-btn-secondary"
              disabled={busy || !customText.trim()}
              onClick={() => {
                void onAnswer({ option: freeformOpt.number, text: customText.trim(), expected_fingerprint: fp });
                setCustomText("");
              }}
            >
              提交文本
            </button>
          </>
        )}
        <button
          type="button"
          className="herdr-text-btn"
          disabled={busy}
          onClick={() => void onAnswer({ cancel: true, expected_fingerprint: fp })}
        >
          取消 (Esc)
        </button>
      </div>
    </section>
  );
}

export interface ChatViewProps {
  api: HerdrApi;
  machineId: string;
  items: readonly ChatItem[];
  approval: BlockedApproval | null;
  status: string;
  fallbackText: string;
  rawScreenOpen: boolean;
  rawScreenText: string;
  approvalBusy: boolean;
  onAnswer: (body: { option?: number; text?: string; cancel?: boolean; expected_fingerprint?: string }) => Promise<void>;
}

export function HerdrChatView(props: ChatViewProps) {
  const {
    api,
    machineId,
    items,
    approval,
    status,
    fallbackText,
    rawScreenOpen,
    rawScreenText,
    approvalBusy,
    onAnswer,
  } = props;

  const scrollRef = useRef<HTMLDivElement>(null);
  const bottomRef = useRef<HTMLDivElement>(null);
  const [lightboxUrl, setLightboxUrl] = useState<string | null>(null);

  useEffect(() => {
    const scroller = scrollRef.current;
    if (!scroller) return;
    const dist = scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight;
    if (dist < 160 || items.length <= 2) {
      const reduced = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
      bottomRef.current?.scrollIntoView({ behavior: reduced ? "auto" : "smooth", block: "end" });
    }
  }, [items.length, approval?.question]);

  useEffect(() => {
    if (!lightboxUrl) return;
    const onKey = (ev: KeyboardEvent) => {
      if (ev.key === "Escape") setLightboxUrl(null);
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [lightboxUrl]);

  return (
    <div ref={scrollRef} className="herdr-chat-scroll">
      <div className="herdr-chat-column">
        {items.length === 0 && !fallbackText && (
          <div className="herdr-chat-waiting">
            {status === "working" ? "Agent 正在启动并准备上下文…" : "已连接会话，发送第一条指令开始。"}
          </div>
        )}

        {items.length === 0 && fallbackText && (
          <div className="herdr-fallback-card">
            <div className="herdr-fallback-label">尚未生成结构化 Transcript，展示当前窗格快照</div>
            <pre className="herdr-tool-pre">{fallbackText}</pre>
          </div>
        )}

        {items.map((item) => {
          if (item.kind === "user") {
            const cleanText = cleanUserDisplayText(item.text || "");
            return (
              <article key={item.id} className="herdr-msg is-user">
                <div className="herdr-user-bubble">
                  {item.images && item.images.length > 0 && (
                    <div className="herdr-msg-images">
                      {item.images.map((p, idx) => (
                        <HerdrImage key={`${p}-${idx}`} api={api} machineId={machineId} path={p} onOpen={setLightboxUrl} />
                      ))}
                    </div>
                  )}
                  {cleanText && <p className="herdr-user-text">{cleanText}</p>}
                </div>
              </article>
            );
          }
          if (item.kind === "thinking") {
            return <ThinkingRow key={item.id} item={item} />;
          }
          if (item.kind === "tool") {
            return <ToolRow key={item.id} item={item} />;
          }
          if (item.kind === "notice") {
            return (
              <div key={item.id} className="herdr-working-note">
                {item.text}
              </div>
            );
          }
          return (
            <article key={item.id} className="herdr-msg is-assistant">
              {renderProseBlocks(item.text || "")}
            </article>
          );
        })}

        {approval && <ApprovalCard approval={approval} busy={approvalBusy} onAnswer={onAnswer} />}

        {status === "working" && !approval && (
          <div className="herdr-working-note">正在处理并持续读取事件流…</div>
        )}

        {rawScreenOpen && (
          <section className="herdr-raw-drawer" aria-label="原始终端输出">
            <div className="herdr-raw-label">原始终端回看（只读快照）</div>
            <pre className="herdr-tool-pre">{rawScreenText || "（空）"}</pre>
          </section>
        )}

        <div ref={bottomRef} />
      </div>

      {lightboxUrl && (
        <div className="herdr-modal-scrim" role="dialog" aria-modal="true" aria-label="图片预览" onClick={() => setLightboxUrl(null)}>
          <img className="herdr-lightbox-img" src={lightboxUrl} alt="放大预览" />
        </div>
      )}
    </div>
  );
}

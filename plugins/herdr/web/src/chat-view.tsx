/** Herdr 专属附件预览、风控审批卡片、改动文件聚合条与运行中模型切换横幅。 */
import { useEffect, useRef, useState } from "react";
import type { HerdrApi } from "./api";
import type { ChangedFilesSummary } from "./timeline";
import type { BlockedApproval, HerdrVisualDocument, PendingModelSwitch } from "./types";

const VISUAL_CHANNEL = "akashic.visual.v1";
const VISUAL_FRAME_URL = "/visuals/frame.html";
const VISUAL_TOKENS = [
  "type-reading",
  "color-action-primary",
  "color-text-muted",
  "color-text-primary",
  "color-text-secondary",
  "color-bg-canvas",
  "color-bg-surface",
  "color-border-default",
  "color-border-strong",
  ...[1, 2, 3, 4, 5, 6].map((i) => `chart-${i}`),
];

const VISUAL_BRIDGE = `<script>(() => {
  const send = (type, value) => parent.postMessage({channel: '${VISUAL_CHANNEL}', type, value}, '*');
  let queued = false, last = 0;
  const measure = () => {
    queued = false;
    const height = Math.ceil(document.body.getBoundingClientRect().height);
    if (height !== last) { last = height; send('height', height); }
  };
  const resize = () => { if (!queued) { queued = true; requestAnimationFrame(measure); } };
  window.sendPrompt = (text) => {
    const cleaned = String(text ?? '').trim();
    if (cleaned) send('prompt', cleaned);
  };
  addEventListener('error', event => send('error', event.message));
  addEventListener('unhandledrejection', event => send('error', String(event.reason)));
  addEventListener('message', event => {
    if (event.source !== parent || event.data?.channel !== '${VISUAL_CHANNEL}' || event.data.type !== 'theme') return;
    const el = document.getElementById('ak-host-theme');
    if (el) el.textContent = event.data.value;
    // boundary-ok: 向沙箱 iframe 内的 visuals/frame.html 图表工具包通知主题变更，不跨宿主窗口通信
    dispatchEvent(new CustomEvent('akashic:theme'));
    resize();
  });
  addEventListener('DOMContentLoaded', () => {
    if (typeof ResizeObserver === 'function') new ResizeObserver(resize).observe(document.body);
    measure();
    send('ready', true);
  });
})();</` + `script>`;

function buildVisualThemeCss(host: HTMLElement): string {
  const style = getComputedStyle(host);
  return `:root{${VISUAL_TOKENS.map((t) => `--ak-${t}:${style.getPropertyValue(`--ak-${t}`)};`).join("")}color-scheme:${style.colorScheme};}`;
}

function injectVisualBridge(html: string, theme: string): string {
  const style = `<style id="ak-host-theme">${theme}</style>`;
  const end = html.search(/<\/head\s*>/i);
  const themed = end < 0 ? html : html.slice(0, end) + style + html.slice(end);
  const inject = end < 0 ? VISUAL_BRIDGE + style : VISUAL_BRIDGE;
  const head = /<head\b[^>]*>/i.exec(themed) ?? /<html\b[^>]*>/i.exec(themed) ?? /<!doctype[^>]*>/i.exec(themed);
  if (!head) return inject + themed;
  const at = head.index + head[0].length;
  return themed.slice(0, at) + inject + themed.slice(at);
}

/** 复用 Akashic Visuals 沙箱入口（/visuals/frame.html）：不透明源隔离、主题实时同步、高度自适应与 sendPrompt 回传。 */
export function HerdrVisualFrame({
  html,
  title,
  fillHeight = false,
  onSendPrompt,
}: {
  html: string;
  title: string;
  fillHeight?: boolean;
  onSendPrompt?: (prompt: string) => void;
}) {
  const hostRef = useRef<HTMLDivElement>(null);
  const sendPromptRef = useRef(onSendPrompt);
  sendPromptRef.current = onSendPrompt;
  const [status, setStatus] = useState<string>("正在打开交互图…");
  const [error, setError] = useState<string>("");

  useEffect(() => {
    const host = hostRef.current;
    if (!host || !html) return;
    setError("");
    setStatus("正在打开交互图…");

    const frame = document.createElement("iframe");
    frame.className = fillHeight ? "herdr-visual-frame is-fill" : "herdr-visual-frame";
    frame.title = title || "交互图";
    frame.sandbox.add("allow-scripts");
    frame.referrerPolicy = "no-referrer";
    frame.style.visibility = "hidden";
    if (!fillHeight) frame.style.height = "320px";

    let ready = false;
    let loads = 0;
    let documentHtml = injectVisualBridge(html, buildVisualThemeCss(host));
    let timeout = window.setTimeout(() => {
      if (!ready) {
        frame.remove();
        setStatus("");
        setError("交互图加载超时（请确认 Visuals 插件已启用）");
      }
    }, 10_000);

    const fail = (message: string) => {
      window.clearTimeout(timeout);
      themeObs.disconnect();
      window.removeEventListener("message", receive);
      frame.remove();
      setStatus("");
      setError(message);
    };

    const receive = (event: MessageEvent) => {
      if (event.source !== frame.contentWindow || event.origin !== "null" || event.data?.channel !== VISUAL_CHANNEL) return;
      if (event.data.type === "ready") {
        ready = true;
        window.clearTimeout(timeout);
        frame.style.visibility = "visible";
        setStatus("");
      } else if (event.data.type === "height" && !fillHeight && Number.isFinite(event.data.value)) {
        frame.style.height = `${Math.max(80, Math.min(1600, Number(event.data.value)))}px`;
      } else if (event.data.type === "prompt" && typeof event.data.value === "string") {
        const text = event.data.value.trim().slice(0, 4000);
        if (text) sendPromptRef.current?.(text);
      } else if (event.data.type === "error" && typeof event.data.value === "string") {
        const msg = event.data.value.slice(0, 300);
        if (ready) setStatus(`本次交互计算遇到问题：${msg}`);
        else fail(msg);
      }
    };
    window.addEventListener("message", receive);

    frame.addEventListener("load", () => {
      loads += 1;
      if (loads === 1) {
        frame.contentWindow?.postMessage({ channel: VISUAL_CHANNEL, type: "init", document: documentHtml }, "*");
        documentHtml = "";
      } else if (loads > 2) {
        fail("文档发生了不允许的导航");
      }
    });

    const themeObs = new MutationObserver(() => {
      frame.contentWindow?.postMessage({ channel: VISUAL_CHANNEL, type: "theme", value: buildVisualThemeCss(host) }, "*");
    });
    themeObs.observe(document.documentElement, { attributes: true, attributeFilter: ["data-theme", "style", "class"] });

    frame.src = VISUAL_FRAME_URL;
    host.replaceChildren(frame);

    return () => {
      window.clearTimeout(timeout);
      themeObs.disconnect();
      window.removeEventListener("message", receive);
      frame.remove();
    };
  }, [fillHeight, html, title]);

  return (
    <div className={fillHeight ? "herdr-visual-card is-fill" : "herdr-visual-card"}>
      <div ref={hostRef} className={fillHeight ? "herdr-visual-stage is-fill" : "herdr-visual-stage"} />
      {status ? (
        <p className="herdr-visual-status" role="status">
          {status}
        </p>
      ) : null}
      {error ? (
        <p className="herdr-visual-error" role="alert">
          {error}
        </p>
      ) : null}
    </div>
  );
}

/** Herdr 会话内联可视化卡片：按不可变 visualId 读取自包含 HTML 并在沙箱 iframe 中渲染。 */
export function HerdrVisualCard({
  api,
  visualId,
  fallbackTitle,
  visualsEnabled = true,
  onSendPrompt,
}: {
  api: HerdrApi;
  visualId: string;
  fallbackTitle?: string;
  visualsEnabled?: boolean;
  onSendPrompt?: (prompt: string) => void;
}) {
  const [doc, setDoc] = useState<HerdrVisualDocument | null>(null);
  const [error, setError] = useState<string>("");

  useEffect(() => {
    let alive = true;
    setError("");
    setDoc(null);
    void api
      .readVisual(visualId)
      .then((res) => {
        if (alive) setDoc(res);
      })
      .catch((err) => {
        if (alive) setError(err instanceof Error ? err.message : String(err));
      });
    return () => {
      alive = false;
    };
  }, [api, visualId]);

  if (error) {
    return (
      <div className="herdr-visual-card">
        <p className="herdr-visual-error" role="alert">
          无法加载交互图：{error}
        </p>
      </div>
    );
  }
  if (!doc) {
    return (
      <div className="herdr-visual-card">
        <p className="herdr-visual-status" role="status">
          正在载入交互图…
        </p>
      </div>
    );
  }
  if (!visualsEnabled) {
    return (
      <div className="herdr-visual-card">
        <p className="herdr-visual-status" role="status">
          {doc.title || fallbackTitle || "交互图"}
          {doc.summary ? ` · ${doc.summary}` : ""}（Visuals 插件未启用）
        </p>
      </div>
    );
  }
  return <HerdrVisualFrame html={doc.html} title={doc.title || fallbackTitle || "交互图"} onSendPrompt={onSendPrompt} />;
}

export function HerdrImage({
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

/** 纸张风控审批卡片：2px 语义竖线、高危命令禁用“永久放行”、键盘快捷键 1-9/Esc、支持多选与自定义文本。 */
export function ApprovalCard({
  approval,
  busy,
  shortcutsEnabled = true,
  onAnswer,
  onRefresh,
  onOpenTerminal,
}: {
  approval: BlockedApproval;
  busy: boolean;
  shortcutsEnabled?: boolean;
  onAnswer: (body: { option?: number; options?: number[]; text?: string; cancel?: boolean; expected_fingerprint?: string }) => Promise<void>;
  onRefresh?: () => void;
  onOpenTerminal?: () => void;
}) {
  const [customText, setCustomText] = useState("");
  const customInput = useRef<HTMLInputElement>(null);
  const [checkedSet, setCheckedSet] = useState<Set<number>>(
    () => new Set(approval.options.filter((o) => o.checked && !o.allows_text).map((o) => o.number)),
  );
  const isMulti = Boolean(approval.multi_select || approval.kind === "checkbox");
  const isSubagent = approval.kind === "agy_approval";
  const freeformOpt = approval.options.find((o) => o.allows_text && !o.blocked_by_danger);
  const terminalText = isMulti && freeformOpt?.checked != null;
  const text = customText.trim();
  const fp = approval.fingerprint;

  const submit = () => {
    if (busy) return;
    if (isMulti && (checkedSet.size || text)) {
      void onAnswer({ options: [...checkedSet].sort((a, b) => a - b), text: text || undefined, expected_fingerprint: fp });
    } else if (freeformOpt && text) {
      void onAnswer({ option: freeformOpt.number, text, expected_fingerprint: fp });
    }
  };

  useEffect(() => {
    if (!shortcutsEnabled || isSubagent) return;
    const onKeyDown = (ev: KeyboardEvent) => {
      if (ev.defaultPrevented || busy || ev.isComposing) return;
      const target = ev.target as HTMLElement | null;
      if (target && (target.tagName === "INPUT" || target.tagName === "TEXTAREA" || target.isContentEditable)) {
        return;
      }
      if (ev.key === "Escape") {
        ev.preventDefault();
        void onAnswer({ cancel: true, expected_fingerprint: fp });
        return;
      }
      if (!isMulti && /^[1-9]$/.test(ev.key)) {
        const num = Number(ev.key);
        const opt = approval.options.find((o) => o.number === num);
        if (opt && !opt.blocked_by_danger) {
          ev.preventDefault();
          if (opt.allows_text) customInput.current?.focus();
          else void onAnswer({ option: opt.number, expected_fingerprint: fp });
        }
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [approval.options, busy, fp, isMulti, isSubagent, onAnswer, shortcutsEnabled]);

  const toggleMulti = (num: number) => {
    setCheckedSet((prev) => {
      const next = new Set(prev);
      if (next.has(num)) next.delete(num);
      else next.add(num);
      return next;
    });
  };

  return (
    <section
      className={`herdr-approval-card${approval.dangerous ? " is-dangerous" : ""}`}
      aria-label="等待人工确认"
    >
      <div className="herdr-approval-head">
        <span className="herdr-approval-eyebrow">
          {approval.dangerous ? "高风险操作" : isSubagent ? "子任务审批" : isMulti ? "可多选" : freeformOpt ? "请选择" : "需要确认"}
        </span>
        <span className="herdr-approval-keys" aria-hidden="true">
          {isSubagent ? "拒绝需在管理页确认" : isMulti ? "勾选后提交 · Esc 取消" : "快捷键 1–9 · Esc 取消"}
        </span>
      </div>
      <h3 className="herdr-approval-question">{approval.question}</h3>
      {approval.dangerous && approval.danger_reason ? (
        <p className="herdr-approval-danger-note" role="alert">
          检测到高危命令（{approval.danger_reason}），已锁定「始终允许」选项，仅支持单次放行或拒绝。
        </p>
      ) : null}
      {approval.context && <pre className="herdr-approval-ctx">{approval.context}</pre>}
      <div className="herdr-approval-options">
        {approval.options.map((opt) => {
          const locked = Boolean(opt.blocked_by_danger);
          if (opt.allows_text && !locked) return null;
          const isChecked = checkedSet.has(opt.number);
          return (
            <button
              key={opt.number}
              type="button"
              className={`herdr-approval-opt${!isMulti && opt.selected && !locked ? " is-default" : ""}${isMulti && isChecked ? " is-checked" : ""}${locked ? " is-locked" : ""}`}
              disabled={busy || locked}
              aria-pressed={isMulti ? isChecked : undefined}
              title={locked ? "高危命令禁止永久放行" : undefined}
              onClick={() => {
                if (isMulti) toggleMulti(opt.number);
                else void onAnswer({ option: opt.number, expected_fingerprint: fp });
              }}
            >
              {!isSubagent && <span className="herdr-approval-num">{isMulti ? (isChecked ? "✓" : "○") : opt.number}</span>}
              <span>{opt.label}</span>
              {locked ? <span className="herdr-approval-lock">已锁定</span> : null}
            </button>
          );
        })}
      </div>
      <div className="herdr-approval-custom">
        {freeformOpt && !terminalText ? (
          <input
            ref={customInput}
            value={customText}
            disabled={busy}
            onChange={(e) => setCustomText(e.target.value)}
            aria-label="自填答案"
            placeholder={isMulti ? "也可以补充自己的答案" : `${freeformOpt.number} · 输入自己的答案`}
            onKeyDown={(e) => {
              if (e.key !== "Enter" || e.nativeEvent.isComposing) return;
              e.preventDefault();
              submit();
            }}
          />
        ) : null}
        {isMulti ? (
          <button
            type="button"
            className="herdr-btn-primary"
            disabled={busy || (!checkedSet.size && !text)}
            onClick={submit}
          >
            提交答案 ({checkedSet.size + (text ? 1 : 0)})
          </button>
        ) : freeformOpt ? (
          <button type="button" className="herdr-btn-primary" disabled={busy || !text} onClick={submit}>
            提交答案
          </button>
        ) : null}
        {!isSubagent && !approval.options.some((o) => /取消|cancel|\besc\b/i.test(o.label)) ? (
          <button
            type="button"
            className="herdr-text-btn"
            disabled={busy}
            onClick={() => void onAnswer({ cancel: true, expected_fingerprint: fp })}
          >
            取消
          </button>
        ) : null}
        {approval.kind === "raw" && onRefresh ? (
          <button
            type="button"
            className="herdr-text-btn"
            disabled={busy}
            onClick={onRefresh}
          >
            刷新状态
          </button>
        ) : null}
        {(approval.kind === "raw" || terminalText) && onOpenTerminal ? (
          <button
            type="button"
            className="herdr-text-btn"
            disabled={busy}
            onClick={onOpenTerminal}
          >
            {terminalText ? "在终端自填" : "打开终端处理"}
          </button>
        ) : null}
      </div>
    </section>
  );
}

/** 运行中预约模型切换提示条（挂载于 aboveComposer）。 */
export function PendingModelBanner({ pending }: { pending: PendingModelSwitch }) {
  return (
    <div className="herdr-pending-banner" role="status">
      <span className="herdr-pending-banner__dot" aria-hidden="true" />
      <span>
        已预约切换模型至 <strong>{pending.model}</strong>
        {pending.effort ? ` · ${pending.effort}` : ""}，本轮回复结束后自动生效
      </span>
    </div>
  );
}

/** 运行中预约权限模式切换提示条（挂载于 aboveComposer）。 */
export function PendingPermissionBanner({ label }: { label: string }) {
  return (
    <div className="herdr-pending-banner" role="status">
      <span className="herdr-pending-banner__dot" aria-hidden="true" />
      <span>
        已预约切换审批模式至 <strong>{label}</strong>，本轮回复结束后自动原位续接生效
      </span>
    </div>
  );
}

/** 对齐 Akashic workspace_changes 的克制尾注：默认仅一行 12px 轻下划线文字（无卡片无描边），点击就地展开文件与 Diff，并可一键在右侧工作台定位。 */
export function ChangedFilesBar({
  summary,
  onOpenInWorkbench,
}: {
  summary: ChangedFilesSummary;
  onOpenInWorkbench?: (path: string) => void;
}) {
  const [open, setOpen] = useState(false);
  const [expandedFile, setExpandedFile] = useState<string>("");
  if (!summary.files.length) return null;

  const statsPart = [
    summary.totalAdded > 0 ? `+${summary.totalAdded}` : "",
    summary.totalRemoved > 0 ? `−${summary.totalRemoved}` : "",
  ]
    .filter(Boolean)
    .join(" ");
  const triggerText = `改动了 ${summary.files.length} 个文件${statsPart ? ` ${statsPart}` : ""}`;

  return (
    <section className="herdr-changed-files" aria-label="本会话改动文件汇总">
      <button
        type="button"
        className="herdr-changed-files__link"
        aria-expanded={open}
        title={open ? "收起改动明细" : "查看改动明细"}
        onClick={() => {
          const next = !open;
          setOpen(next);
          if (next && summary.files.length === 1 && !expandedFile) {
            setExpandedFile(summary.files[0].path);
          }
        }}
      >
        {triggerText}
      </button>
      {open ? (
        <ul className="herdr-changed-files__list">
          {summary.files.map((f) => {
            const isExpanded = expandedFile === f.path;
            return (
              <li key={f.path} className="herdr-changed-files__item">
                <div className="herdr-changed-files__row-wrap">
                  <button
                    type="button"
                    className="herdr-changed-files__row"
                    aria-expanded={isExpanded}
                    onClick={() => setExpandedFile(isExpanded ? "" : f.path)}
                  >
                    <code className="herdr-changed-files__path">{f.path}</code>
                    <span className="herdr-changed-files__stats">
                      {f.added > 0 ? <em className="is-add">+{f.added}</em> : null}
                      {f.removed > 0 ? <em className="is-del">−{f.removed}</em> : null}
                    </span>
                  </button>
                  {onOpenInWorkbench ? (
                    <button
                      type="button"
                      className="herdr-changed-files__open"
                      title="在右侧工作台查看此文件改动"
                      onClick={() => onOpenInWorkbench(f.path)}
                    >
                      工作台
                    </button>
                  ) : null}
                </div>
                {isExpanded && f.diff ? (
                  <pre className="herdr-changed-files__diff">
                    {f.diff.split("\n").map((line, idx) => {
                      const cls = line.startsWith("+") && !line.startsWith("+++")
                        ? "is-add"
                        : line.startsWith("-") && !line.startsWith("---")
                          ? "is-del"
                          : line.startsWith("@@")
                            ? "is-hunk"
                            : "";
                      return (
                        <span key={idx} className={`herdr-diff-line ${cls}`}>
                          {line}
                          {"\n"}
                        </span>
                      );
                    })}
                  </pre>
                ) : null}
              </li>
            );
          })}
        </ul>
      ) : null}
    </section>
  );
}

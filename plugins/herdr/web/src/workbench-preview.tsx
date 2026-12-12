import { type ReactNode, useEffect, useMemo, useRef, useState } from "react";
import type { HerdrApi } from "./api";
import type { WorkspaceFileResponse } from "./types";
import { CODE_LINE_WINDOW, copyText, formatBytes } from "./workbench-file-utils";
import { HerdrVisualFrame } from "./chat-view";

export function parseFileTabSpec(spec: string): { relPath: string; commit: string } {
  const m = /^(.*)@([0-9a-fA-F]{7,40})$/.exec(spec);
  if (m && m[1]) return { relPath: m[1], commit: m[2] };
  return { relPath: spec, commit: "" };
}

function dynamicCodeFence(excerpt: string): string {
  const runs = excerpt.match(/`+/g);
  const longest = runs ? Math.max(...runs.map((r) => r.length)) : 0;
  return "`".repeat(Math.max(3, longest + 1));
}

function renderInlineMarkdown(text: string): ReactNode[] {
  const out: ReactNode[] = [];
  const tokenRe = /`([^`]+)`|\[([^\]]+)\]\((https?:\/\/[^)\s]+)\)|\*\*([^*]+)\*\*/g;
  let last = 0;
  let k = 0;
  let m: RegExpExecArray | null;
  while ((m = tokenRe.exec(text)) !== null) {
    if (m.index > last) out.push(text.slice(last, m.index));
    if (m[1] !== undefined) {
      out.push(<code key={k++} className="herdr-wb-md-inline-code">{m[1]}</code>);
    } else if (m[2] !== undefined && m[3] !== undefined) {
      out.push(
        <a key={k++} href={m[3]} target="_blank" rel="noopener noreferrer" className="herdr-wb-md-link">
          {m[2]}
        </a>,
      );
    } else if (m[4] !== undefined) {
      out.push(<strong key={k++}>{m[4]}</strong>);
    }
    last = tokenRe.lastIndex;
  }
  if (last < text.length) out.push(text.slice(last));
  return out;
}

function SafeMarkdownView({ text }: { text: string }) {
  const blocks = useMemo(() => {
    const rawLines = text.split("\n");
    const items: (
      | { kind: "code"; lang: string; code: string }
      | { kind: "heading"; level: 2 | 3 | 4; text: string }
      | { kind: "quote"; text: string }
      | { kind: "li"; text: string }
      | { kind: "p"; text: string }
      | { kind: "gap" }
    )[] = [];
    let i = 0;
    while (i < rawLines.length) {
      const ln = rawLines[i];
      const fence = /^(`{3,}|~{3,})(.*)$/.exec(ln.trimStart());
      if (fence) {
        const delim = fence[1][0];
        const minLen = fence[1].length;
        const lang = fence[2].trim();
        const buf: string[] = [];
        i += 1;
        while (i < rawLines.length) {
          const close = rawLines[i].trim();
          if (close.length >= minLen && [...close].every((ch) => ch === delim)) {
            i += 1;
            break;
          }
          buf.push(rawLines[i]);
          i += 1;
        }
        items.push({ kind: "code", lang, code: buf.join("\n") });
        continue;
      }
      if (ln.startsWith("### ")) items.push({ kind: "heading", level: 4, text: ln.slice(4) });
      else if (ln.startsWith("## ")) items.push({ kind: "heading", level: 3, text: ln.slice(3) });
      else if (ln.startsWith("# ")) items.push({ kind: "heading", level: 2, text: ln.slice(2) });
      else if (ln.startsWith("> ")) items.push({ kind: "quote", text: ln.slice(2) });
      else if (/^\s*[-*+]\s+/.test(ln)) items.push({ kind: "li", text: ln.replace(/^\s*[-*+]\s+/, "") });
      else if (!ln.trim()) items.push({ kind: "gap" });
      else items.push({ kind: "p", text: ln });
      i += 1;
    }
    return items;
  }, [text]);

  return (
    <article className="herdr-wb-md-prose">
      {blocks.map((b, idx) => {
        if (b.kind === "code") {
          return (
            <pre key={idx} className="herdr-wb-md-code" data-lang={b.lang || undefined}>
              <code>{b.code}</code>
            </pre>
          );
        }
        if (b.kind === "heading") {
          if (b.level === 2) return <h2 key={idx}>{renderInlineMarkdown(b.text)}</h2>;
          if (b.level === 3) return <h3 key={idx}>{renderInlineMarkdown(b.text)}</h3>;
          return <h4 key={idx}>{renderInlineMarkdown(b.text)}</h4>;
        }
        if (b.kind === "quote") return <blockquote key={idx} className="herdr-wb-md-quote">{renderInlineMarkdown(b.text)}</blockquote>;
        if (b.kind === "li") return <p key={idx} className="herdr-wb-md-li">• {renderInlineMarkdown(b.text)}</p>;
        if (b.kind === "gap") return <div key={idx} className="herdr-wb-md-gap" />;
        return <p key={idx}>{renderInlineMarkdown(b.text)}</p>;
      })}
    </article>
  );
}

/** 渲染单个工作区文件（代码带行号/增量行窗与选行引用、安全 Markdown 阅读、按版本自动释放的光栅图片预览、二进制提示）。 */
export function WorkspaceFileView({
  api,
  machineId,
  cwd,
  relPath,
  commit = "",
  visualsEnabled = true,
  designEnabled = false,
  onPublishToDesign,
  onBack,
  onPinTab,
  onOpenImage,
  onSendRef,
}: {
  api: HerdrApi;
  machineId: string;
  cwd: string;
  relPath: string;
  commit?: string;
  visualsEnabled?: boolean;
  designEnabled?: boolean;
  onPublishToDesign?: (relPath: string, title?: string) => Promise<void>;
  onBack?: () => void;
  onPinTab?: (path: string) => void;
  onOpenImage: (url: string, revokeOnClose?: boolean) => void;
  onSendRef?: (refText: string) => void;
}) {
  const [file, setFile] = useState<WorkspaceFileResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [imgUrl, setImgUrl] = useState("");
  const [imgError, setImgError] = useState("");
  const imgBlobRef = useRef<Blob | null>(null);
  const [rawMode, setRawMode] = useState(false);
  const [publishingDesign, setPublishingDesign] = useState(false);
  const [publishError, setPublishError] = useState("");
  const [selRange, setSelRange] = useState<{ start: number; end: number } | null>(null);
  const [visibleLineLimit, setVisibleLineLimit] = useState(CODE_LINE_WINDOW);
  const [copied, setCopied] = useState(false);
  const [refFeedback, setRefFeedback] = useState("");
  const copyTimerRef = useRef(0);
  const refTimerRef = useRef(0);

  useEffect(() => {
    return () => {
      window.clearTimeout(copyTimerRef.current);
      window.clearTimeout(refTimerRef.current);
    };
  }, []);

  useEffect(() => {
    let alive = true;
    const ac = new AbortController();
    let localUrl = "";
    window.clearTimeout(copyTimerRef.current);
    window.clearTimeout(refTimerRef.current);
    setCopied(false);
    setRefFeedback("");
    setLoading(true);
    setError("");
    setImgError("");
    setFile(null);
    setImgUrl("");
    imgBlobRef.current = null;
    setSelRange(null);
    setRawMode(false);
    setVisibleLineLimit(CODE_LINE_WINDOW);
    void api
      .workspaceFile(machineId, cwd, relPath, 262_144, commit)
      .then((res) => {
        if (!alive) return;
        setFile(res);
        if (res.is_image && !commit) {
          void api
            .fetchWorkspaceImageBlob(machineId, cwd, res.path, ac.signal)
            .then((blob) => {
              if (!alive) return;
              imgBlobRef.current = blob;
              localUrl = URL.createObjectURL(blob);
              setImgUrl(localUrl);
            })
            .catch((imgErr) => {
              if (!alive || ac.signal.aborted) return;
              setImgError(imgErr instanceof Error ? imgErr.message : String(imgErr));
            });
        }
      })
      .catch((err) => {
        if (alive) setError(err instanceof Error ? err.message : String(err));
      })
      .finally(() => {
        if (alive) setLoading(false);
      });
    return () => {
      alive = false;
      ac.abort();
      imgBlobRef.current = null;
      if (localUrl) URL.revokeObjectURL(localUrl);
    };
  }, [api, machineId, cwd, relPath, commit]);

  const lines = useMemo(() => (file && !file.is_binary ? file.text.split("\n") : []), [file]);
  const shownLines = useMemo(() => lines.slice(0, visibleLineLimit), [lines, visibleLineLimit]);

  const handleLineClick = (lineNo: number, shift: boolean) => {
    setSelRange((prev) => {
      if (shift && prev) {
        return { start: Math.min(prev.start, lineNo), end: Math.max(prev.end, lineNo) };
      }
      if (prev && prev.start === lineNo && prev.end === lineNo) return null;
      return { start: lineNo, end: lineNo };
    });
  };

  const buildRefSnippet = () => {
    if (!file) return "";
    const labelPath = commit ? `${file.path}@${commit.slice(0, 7)}` : file.path;
    if (selRange) {
      const a = Math.max(1, selRange.start);
      const b = Math.min(lines.length, selRange.end);
      const tag = a === b ? `@${labelPath}:${a}` : `@${labelPath}:${a}-${b}`;
      const excerpt = lines.slice(a - 1, b).join("\n");
      const fence = dynamicCodeFence(excerpt);
      return `> ${tag}\n${fence}\n${excerpt}\n${fence}`;
    }
    return `@${labelPath}`;
  };

  return (
    <div className="herdr-wb-file-view">
      <header className="herdr-wb-subbar">
        <div className="herdr-wb-subbar-left">
          {onBack ? (
            <button type="button" className="herdr-wb-icon-btn" onClick={onBack} title="返回目录" aria-label="返回目录">
              <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
                <path d="m15 18-6-6 6-6" />
              </svg>
            </button>
          ) : null}
          <span className="herdr-wb-file-path" title={commit ? `${relPath} @ ${commit}` : relPath}>
            {commit ? `${relPath} @ ${commit.slice(0, 7)}` : relPath}
          </span>
          {file ? <span className="herdr-wb-meta-pill">{formatBytes(file.size)}</span> : null}
          {file?.truncated ? <span className="herdr-wb-meta-pill is-warn">已截断前 256 KB</span> : null}
        </div>
        <div className="herdr-wb-subbar-right">
          {file && !file.is_binary && /\.html?$/i.test(file.name) ? (
            <>
              {visualsEnabled ? (
                <button
                  type="button"
                  className={`herdr-wb-text-btn${rawMode ? " is-active" : ""}`}
                  onClick={() => setRawMode((v) => !v)}
                >
                  {rawMode ? "预览" : "源码"}
                </button>
              ) : null}
              {designEnabled && onPublishToDesign && !commit ? (
                <button
                  type="button"
                  className="herdr-wb-text-btn"
                  disabled={publishingDesign}
                  title="将此 HTML 发布到右侧「设计」工作台预览"
                  onClick={() => {
                    setPublishError("");
                    setPublishingDesign(true);
                    void onPublishToDesign(relPath, file.name.replace(/\.html?$/i, ""))
                      .catch((err) => setPublishError(err instanceof Error ? err.message : String(err)))
                      .finally(() => setPublishingDesign(false));
                  }}
                >
                  {publishingDesign ? "发布中…" : "发到设计"}
                </button>
              ) : null}
            </>
          ) : null}
          {file?.is_markdown ? (
            <button
              type="button"
              className={`herdr-wb-text-btn${rawMode ? " is-active" : ""}`}
              onClick={() => setRawMode((v) => !v)}
            >
              {rawMode ? "阅读" : "源码"}
            </button>
          ) : null}
          {onPinTab ? (
            <button
              type="button"
              className="herdr-wb-text-btn"
              title="固定为独立标签页"
              onClick={() => onPinTab(commit ? `${relPath}@${commit}` : relPath)}
            >
              独立标签
            </button>
          ) : null}
          {file && !file.is_binary ? (
            <button
              type="button"
              className="herdr-wb-text-btn"
              onClick={() => {
                const text = selRange ? lines.slice(selRange.start - 1, selRange.end).join("\n") : file.text;
                void copyText(text).then((ok) => {
                  if (!ok) return;
                  setCopied(true);
                  window.clearTimeout(copyTimerRef.current);
                  copyTimerRef.current = window.setTimeout(() => setCopied(false), 1600);
                });
              }}
            >
              {copied ? "已复制" : selRange ? `复制 L${selRange.start}${selRange.end > selRange.start ? `-${selRange.end}` : ""}` : "复制"}
            </button>
          ) : null}
          {file ? (
            <button
              type="button"
              className="herdr-wb-text-btn"
              title={selRange ? "复制选区引用或发给当前 Agent" : "复制 @路径 引用"}
              onClick={() => {
                const snippet = buildRefSnippet();
                if (onSendRef) {
                  onSendRef(snippet);
                  setRefFeedback("已引用");
                  window.clearTimeout(refTimerRef.current);
                  refTimerRef.current = window.setTimeout(() => setRefFeedback(""), 1600);
                } else {
                  void copyText(snippet).then((ok) => {
                    if (!ok) return;
                    setRefFeedback("已复制引用");
                    window.clearTimeout(refTimerRef.current);
                    refTimerRef.current = window.setTimeout(() => setRefFeedback(""), 1600);
                  });
                }
              }}
            >
              {refFeedback || (selRange ? "引用选区" : "@引用")}
            </button>
          ) : null}
        </div>
      </header>

      {publishError ? (
        <p className="herdr-visual-error" role="alert">
          发布到设计工作台失败：{publishError}
        </p>
      ) : null}

      <div className="herdr-wb-file-body">
        {loading ? (
          <p className="herdr-wb-state">正在读取文件…</p>
        ) : error ? (
          <p className="herdr-wb-state is-error">{error}</p>
        ) : !file ? null : file.is_image ? (
          <div className="herdr-wb-image-stage">
            {imgError ? (
              <p className="herdr-wb-state is-error">{imgError}</p>
            ) : imgUrl ? (
              <button
                type="button"
                className="herdr-wb-image-btn"
                onClick={() => {
                  const blob = imgBlobRef.current;
                  if (blob) onOpenImage(URL.createObjectURL(blob), true);
                  else onOpenImage(imgUrl, false);
                }}
              >
                <img src={imgUrl} alt={file.name} />
              </button>
            ) : (
              <p className="herdr-wb-state">正在载入图片…</p>
            )}
          </div>
        ) : file.is_binary ? (
          <div className="herdr-wb-binary-card">
            <strong>{file.name}</strong>
            <span>{file.mime}</span>
            <span>{formatBytes(file.size)} · 二进制文件暂不支持文本预览</span>
          </div>
        ) : file.is_markdown && !rawMode ? (
          <SafeMarkdownView text={file.text} />
        ) : visualsEnabled && /\.html?$/i.test(file.name) && !rawMode ? (
          <div className="herdr-wb-html-preview">
            <HerdrVisualFrame html={file.text} title={file.name} fillHeight />
          </div>
        ) : (
          <div className="herdr-wb-code-table" role="region" aria-label={`${file.name} 代码内容`}>
            {shownLines.map((line, i) => {
              const lineNo = i + 1;
              const selected = Boolean(selRange && lineNo >= selRange.start && lineNo <= selRange.end);
              return (
                <div key={lineNo} className={`herdr-wb-code-row${selected ? " is-selected" : ""}`}>
                  <button
                    type="button"
                    className="herdr-wb-code-num"
                    title="点击选中行（Shift+点击选区间）"
                    onClick={(ev) => handleLineClick(lineNo, ev.shiftKey)}
                  >
                    {lineNo}
                  </button>
                  <span className="herdr-wb-code-text">{line || " "}</span>
                </div>
              );
            })}
            {lines.length > shownLines.length ? (
              <div className="herdr-wb-load-more">
                <button
                  type="button"
                  className="herdr-wb-text-btn"
                  onClick={() => setVisibleLineLimit((n) => n + CODE_LINE_WINDOW)}
                >
                  显示更多行（当前 {shownLines.length} / {lines.length}）
                </button>
              </div>
            ) : null}
          </div>
        )}
      </div>
    </div>
  );
}

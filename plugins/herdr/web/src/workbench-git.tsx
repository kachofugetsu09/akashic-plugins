import type { HerdrApi } from "./api";
import type { GitChangedFile, GitDiffResponse, GitStatusResponse, HerdrMachineMeta } from "./types";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { CODE_LINE_WINDOW, copyText } from "./workbench-file-utils";

export function GitTabIcon() {
  return (
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.75" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <circle cx="6" cy="6" r="3" />
      <circle cx="18" cy="18" r="3" />
      <path d="M6 9v6a3 3 0 0 0 3 3h6" />
      <path d="M18 15V9a3 3 0 0 0-3-3h-2" />
    </svg>
  );
}

interface ParsedDiffRow {
  kind: "meta" | "hunk" | "add" | "del" | "ctx";
  text: string;
  oldLine: number | null;
  newLine: number | null;
}

function parseUnifiedDiff(patch: string): ParsedDiffRow[] {
  const rows: ParsedDiffRow[] = [];
  let left = 0;
  let right = 0;
  let inHunk = false;
  for (const text of patch.split("\n")) {
    const hunk = /^@@ -(\d+)(?:,\d+)? \+(\d+)/.exec(text);
    if (text.startsWith("diff --git ")) inHunk = false;
    if (hunk) {
      left = Number(hunk[1]);
      right = Number(hunk[2]);
      inHunk = true;
      rows.push({ kind: "hunk", text, oldLine: null, newLine: null });
    } else if (!inHunk) {
      if (/^(new|deleted) file mode|^Binary files/.test(text)) {
        rows.push({ kind: "meta", text, oldLine: null, newLine: null });
      }
    } else if (text.startsWith("+")) {
      rows.push({ kind: "add", text, oldLine: null, newLine: right++ });
    } else if (text.startsWith("-")) {
      rows.push({ kind: "del", text, oldLine: left++, newLine: null });
    } else if (text.startsWith(" ")) {
      rows.push({ kind: "ctx", text, oldLine: left++, newLine: right++ });
    } else if (text) {
      rows.push({ kind: "meta", text, oldLine: null, newLine: null });
    }
  }
  return rows;
}

/** Git 改动与 Diff 标签（对齐 Akashic workspace_changes + Alma artifacts_git，支持本机与 SSH 远端）。 */
export function GitTabPanel({
  api,
  machine,
  cwd,
  active,
  initialFile,
  onClearInitialFile,
  onOpenInFiles,
}: {
  api: HerdrApi;
  machine: HerdrMachineMeta;
  cwd: string;
  active: boolean;
  initialFile?: string | null;
  onClearInitialFile?: () => void;
  onOpenInFiles: (relPath: string, commit?: string) => void;
}) {
  const [scope, setScope] = useState("wt");
  const [status, setStatus] = useState<GitStatusResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const [filter, setFilter] = useState("");
  const [selectedPath, setSelectedPath] = useState<string>("");
  const [missingFocusPath, setMissingFocusPath] = useState<string>("");
  const [diff, setDiff] = useState<GitDiffResponse | null>(null);
  const [diffLoading, setDiffLoading] = useState(false);
  const [diffError, setDiffError] = useState("");
  const [copiedDiff, setCopiedDiff] = useState(false);
  const [diffLineLimit, setDiffLineLimit] = useState(CODE_LINE_WINDOW);
  const [refreshTick, setRefreshTick] = useState(0);
  const [diffPollTick, setDiffPollTick] = useState(0);

  const statusReqIdRef = useRef(0);
  const diffReqIdRef = useRef(0);
  const statusInFlightRef = useRef(false);
  const copyTimerRef = useRef(0);
  const lastSelSigRef = useRef("");
  const requestedFocusRef = useRef<string | null>(null);

  useEffect(() => {
    return () => window.clearTimeout(copyTimerRef.current);
  }, []);

  useEffect(() => {
    statusReqIdRef.current += 1;
    diffReqIdRef.current += 1;
    setScope("wt");
    setStatus(null);
    setSelectedPath("");
    setMissingFocusPath("");
    setDiff(null);
    setDiffError("");
    lastSelSigRef.current = "";
    requestedFocusRef.current = null;
  }, [machine.id, cwd]);

  const normalizeRelFile = useCallback(
    (rawPath: string): string => {
      const cleaned = rawPath.replace(/\\/g, "/").trim();
      const rootNorm = cwd.replace(/\\/g, "/").replace(/\/+$/, "");
      if (rootNorm && cleaned.startsWith(`${rootNorm}/`)) {
        return cleaned.slice(rootNorm.length + 1);
      }
      return cleaned.replace(/^\/+/, "");
    },
    [cwd],
  );

  useEffect(() => {
    if (!initialFile) return;
    const rel = normalizeRelFile(initialFile);
    setScope("wt");
    requestedFocusRef.current = rel;
    setMissingFocusPath("");
    setSelectedPath(rel);
    setDiff(null);
    onClearInitialFile?.();
  }, [initialFile, normalizeRelFile, onClearInitialFile]);

  const loadStatus = useCallback(
    async (silent = false) => {
      if (!cwd || !machine.online) return;
      if (silent && statusInFlightRef.current) return;
      statusInFlightRef.current = true;
      const reqId = ++statusReqIdRef.current;
      if (!silent) setLoading(true);
      setError("");
      try {
        const res = await api.gitStatus(machine.id, cwd, scope);
        if (reqId !== statusReqIdRef.current) return;
        setStatus(res);
        setSelectedPath((prev) => {
          const wanted = requestedFocusRef.current;
          if (wanted) {
            requestedFocusRef.current = null;
            if (res.files.some((f) => f.path === wanted)) {
              setMissingFocusPath("");
              return wanted;
            }
            setMissingFocusPath(wanted);
            return wanted;
          }
          if (prev && res.files.some((f) => f.path === prev)) {
            setMissingFocusPath("");
            const hit = res.files.find((f) => f.path === prev);
            const sig = hit ? `${hit.status}:${hit.added ?? ""}:${hit.removed ?? ""}` : "";
            if (sig && lastSelSigRef.current && sig !== lastSelSigRef.current) {
              setDiffPollTick((n) => n + 1);
            }
            lastSelSigRef.current = sig;
            return prev;
          }
          if (prev && prev === missingFocusPath) return prev;
          setMissingFocusPath("");
          const nextPath = res.files[0]?.path ?? "";
          const firstHit = res.files[0];
          lastSelSigRef.current = firstHit ? `${firstHit.status}:${firstHit.added ?? ""}:${firstHit.removed ?? ""}` : "";
          return nextPath;
        });
      } catch (err) {
        if (reqId !== statusReqIdRef.current) return;
        if (!silent) setError(err instanceof Error ? err.message : String(err));
      } finally {
        statusInFlightRef.current = false;
        if (reqId === statusReqIdRef.current && !silent) setLoading(false);
      }
    },
    [api, machine.id, machine.online, cwd, scope, missingFocusPath],
  );

  useEffect(() => {
    if (!active) return;
    void loadStatus(false);
    const id = window.setInterval(() => void loadStatus(true), 4500);
    return () => window.clearInterval(id);
  }, [active, loadStatus, refreshTick]);

  useEffect(() => {
    const reqId = ++diffReqIdRef.current;
    window.clearTimeout(copyTimerRef.current);
    setCopiedDiff(false);
    setDiffLineLimit(CODE_LINE_WINDOW);
    // 切换文件或范围时立刻清空旧 Diff，避免「复制 Diff」误复制上一份补丁
    setDiff(null);
    setDiffError("");
    if (!active || !cwd || !machine.online || !selectedPath) {
      setDiffLoading(false);
      return;
    }
    setDiffLoading(true);
    const commit = scope.startsWith("commit:") ? scope.slice(7) : "";
    void api
      .gitDiff(machine.id, cwd, selectedPath, commit)
      .then((res) => {
        if (reqId !== diffReqIdRef.current) return;
        setDiff(res);
      })
      .catch((err) => {
        if (reqId !== diffReqIdRef.current) return;
        setDiffError(err instanceof Error ? err.message : String(err));
      })
      .finally(() => {
        if (reqId === diffReqIdRef.current) setDiffLoading(false);
      });
  }, [api, active, machine.id, machine.online, cwd, selectedPath, scope, refreshTick, diffPollTick]);

  const groupedFiles = useMemo(() => {
    const q = filter.trim().toLowerCase();
    const list = (status?.files ?? []).filter((f) => !q || f.path.toLowerCase().includes(q));
    const groups = new Map<string, GitChangedFile[]>();
    for (const f of list) {
      const idx = f.path.lastIndexOf("/");
      const dir = idx >= 0 ? f.path.slice(0, idx + 1) : "";
      groups.set(dir, [...(groups.get(dir) ?? []), f]);
    }
    return [...groups.entries()].sort(([a], [b]) => a.localeCompare(b));
  }, [status, filter]);

  const diffRows = useMemo(() => (diff?.patch ? parseUnifiedDiff(diff.patch) : []), [diff]);
  const shownDiffRows = useMemo(() => diffRows.slice(0, diffLineLimit), [diffRows, diffLineLimit]);
  const currentCommit = scope.startsWith("commit:") ? scope.slice(7) : "";

  if (!cwd) {
    return <p className="herdr-wb-state">当前会话未绑定工作目录。</p>;
  }
  if (!machine.online) {
    return <p className="herdr-wb-state is-error">机器「{machine.label}」离线，无法查询 Git 状态。</p>;
  }
  if (status && !status.is_git_repo) {
    return <p className="herdr-wb-state">当前目录不是 Git 仓库。</p>;
  }

  return (
    <div className="herdr-wb-git">
      <header className="herdr-wb-subbar">
        <div className="herdr-wb-subbar-left">
          <select
            className="herdr-wb-scope-select"
            aria-label="改动范围"
            value={scope}
            onChange={(ev) => {
              statusReqIdRef.current += 1;
              diffReqIdRef.current += 1;
              setScope(ev.target.value);
              setStatus(null);
              setSelectedPath("");
              setMissingFocusPath("");
              setDiff(null);
            }}
          >
            <option value="wt">未提交改动{status?.branch ? ` · ${status.branch}` : ""}</option>
            {(status?.commits ?? []).map((c) => (
              <option key={c.sha} value={`commit:${c.sha}`}>
                {c.short} {c.subject.slice(0, 42)} ({c.time})
              </option>
            ))}
          </select>
          {status ? (
            <span className="herdr-wb-git-totals">
              {status.truncated && status.total_files ? `前 ${status.files.length} / ${status.total_files} 个文件` : `${status.files.length} 个文件`}
              {status.total_added > 0 ? <em className="is-add">+{status.total_added}</em> : null}
              {status.total_removed > 0 ? <em className="is-del">−{status.total_removed}</em> : null}
            </span>
          ) : null}
        </div>
        <div className="herdr-wb-subbar-right">
          <button
            type="button"
            className="herdr-wb-icon-btn"
            title="刷新改动"
            aria-label="刷新改动"
            onClick={() => setRefreshTick((n) => n + 1)}
          >
            <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
              <path d="M21 12a9 9 0 1 1-2.6-6.4L21 8" />
              <path d="M21 3v5h-5" />
            </svg>
          </button>
        </div>
      </header>

      {error ? <p className="herdr-wb-state is-error">{error}</p> : null}

      <div className="herdr-wb-git-split">
        <nav className="herdr-wb-git-list" aria-label="变更文件列表">
          <div className="herdr-wb-filter-bar">
            <input
              type="search"
              value={filter}
              placeholder="筛选改动文件…"
              aria-label="筛选改动文件"
              onChange={(ev) => setFilter(ev.target.value)}
            />
          </div>
          {status?.truncated ? (
            <p className="herdr-wb-trunc-note">改动文件过多，已展示前 {status.files.length} 项</p>
          ) : null}
          {loading && !status ? (
            <p className="herdr-wb-state">读取改动中…</p>
          ) : groupedFiles.length === 0 ? (
            <p className="herdr-wb-state">{filter ? "没有匹配的文件" : "工作区干净，暂无改动"}</p>
          ) : (
            <div className="herdr-wb-git-groups">
              {groupedFiles.map(([dir, items]) => (
                <div key={dir || "root"} className="herdr-wb-git-group">
                  {dir ? <div className="herdr-wb-git-dir">{dir}</div> : null}
                  {items.map((f) => {
                    const activeRow = f.path === selectedPath;
                    const shortName = dir ? f.path.slice(dir.length) : f.path;
                    return (
                      <button
                        key={f.path}
                        type="button"
                        className={`herdr-wb-git-file${activeRow ? " is-active" : ""}`}
                        title={f.path}
                        onClick={() => {
                          setMissingFocusPath("");
                          setSelectedPath(f.path);
                        }}
                      >
                        <span className={`herdr-wb-git-badge is-${f.status.toLowerCase()}`}>{f.status}</span>
                        <span className="herdr-wb-git-name">{shortName}</span>
                        <span className="herdr-wb-git-counts">
                          {f.added === null ? (
                            <em>bin</em>
                          ) : (
                            <>
                              {f.added > 0 ? <em className="is-add">+{f.added}</em> : null}
                              {f.removed && f.removed > 0 ? <em className="is-del">−{f.removed}</em> : null}
                            </>
                          )}
                        </span>
                      </button>
                    );
                  })}
                </div>
              ))}
            </div>
          )}
        </nav>

        <section className="herdr-wb-git-diff" aria-label="文件差异详情">
          {!selectedPath ? (
            <p className="herdr-wb-state">选择一个变更文件查看差异</p>
          ) : (
            <>
              <div className="herdr-wb-diff-head">
                <code className="herdr-wb-diff-path" title={selectedPath}>
                  {selectedPath}
                </code>
                <div className="herdr-wb-subbar-right">
                  {diff?.truncated ? <span className="herdr-wb-meta-pill is-warn">已截断</span> : null}
                  <button
                    type="button"
                    className="herdr-wb-text-btn"
                    onClick={() => onOpenInFiles(selectedPath, currentCommit)}
                  >
                    {currentCommit ? "查看该提交版本" : "查看全文"}
                  </button>
                  {diff && diff.path === selectedPath && diff.patch ? (
                    <button
                      type="button"
                      className="herdr-wb-text-btn"
                      onClick={() => {
                        void copyText(diff.patch).then((ok) => {
                          if (!ok) return;
                          setCopiedDiff(true);
                          window.clearTimeout(copyTimerRef.current);
                          copyTimerRef.current = window.setTimeout(() => setCopiedDiff(false), 1500);
                        });
                      }}
                    >
                      {copiedDiff ? "已复制" : "复制 Diff"}
                    </button>
                  ) : null}
                </div>
              </div>
              {missingFocusPath && missingFocusPath === selectedPath ? (
                <p className="herdr-wb-trunc-note">
                  该对话改动文件当前不在工作区未提交列表中（可能已提交或已还原），以下尝试读取实时差异。
                </p>
              ) : null}
              <div className="herdr-wb-diff-scroll">
                {diffLoading ? (
                  <p className="herdr-wb-state">读取差异中…</p>
                ) : diffError ? (
                  <p className="herdr-wb-state is-error">{diffError}</p>
                ) : diff?.is_binary ? (
                  <p className="herdr-wb-state">二进制文件差异，不支持文本 Diff 展示</p>
                ) : diffRows.length === 0 ? (
                  <p className="herdr-wb-state">该文件当前无未提交文本差异</p>
                ) : (
                  <div className="herdr-wb-diff-table">
                    {shownDiffRows.map((row, idx) => (
                      <div key={idx} className={`herdr-wb-diff-row is-${row.kind}`}>
                        <span className="herdr-wb-diff-ln">{row.oldLine ?? ""}</span>
                        <span className="herdr-wb-diff-ln">{row.newLine ?? ""}</span>
                        <span className="herdr-wb-diff-code">{row.text}</span>
                      </div>
                    ))}
                    {diffRows.length > shownDiffRows.length ? (
                      <div className="herdr-wb-load-more">
                        <button
                          type="button"
                          className="herdr-wb-text-btn"
                          onClick={() => setDiffLineLimit((n) => n + CODE_LINE_WINDOW)}
                        >
                          显示更多差异行（当前 {shownDiffRows.length} / {diffRows.length}）
                        </button>
                      </div>
                    ) : null}
                  </div>
                )}
              </div>
            </>
          )}
        </section>
      </div>
    </div>
  );
}

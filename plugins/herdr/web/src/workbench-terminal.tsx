import type { HerdrApi } from "./api";
import type { HerdrMachineMeta, HerdrProjectMeta, HerdrSessionMeta } from "./types";
import { type KeyboardEvent as ReactKeyboardEvent, useEffect, useMemo, useRef, useState } from "react";
import { parseAnsiLines } from "./ansi";
import { copyText } from "./workbench-file-utils";

export function TerminalTabIcon() {
  return (
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.75" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <polyline points="4 17 10 11 4 5" />
      <line x1="12" x2="20" y1="19" y2="19" />
    </svg>
  );
}

/** 多机器实时终端标签（Herdr 屏幕镜像 + 独立辅助 Shell 窗格，按机器/窗格严格隔离输出与输入草稿）。 */
export function TerminalTabPanel({
  api,
  machine,
  project,
  session,
  active,
  onFleetChanged,
}: {
  api: HerdrApi;
  machine: HerdrMachineMeta;
  project: HerdrProjectMeta;
  session: HerdrSessionMeta;
  active: boolean;
  onFleetChanged: () => void;
}) {
  const [targetPaneId, setTargetPaneId] = useState(session.pane_id);
  const [pendingShells, setPendingShells] = useState<{ pane_id: string; title: string }[]>([]);
  const [rawAnsi, setRawAnsi] = useState("");
  const [screenLoadedFor, setScreenLoadedFor] = useState("");
  const [wrap, setWrap] = useState(true);
  const [fontSize, setFontSize] = useState(12);
  const [draftsByPane, setDraftsByPane] = useState<Record<string, string>>({});
  const [sending, setSending] = useState(false);
  const [creating, setCreating] = useState(false);
  const [error, setError] = useState("");
  const [copied, setCopied] = useState(false);
  const lastRevRef = useRef(-1);
  const lastTextRef = useRef("");
  const copyTimerRef = useRef(0);
  const originRef = useRef({ machineId: machine.id, sessionPaneId: session.pane_id });
  const viewportRef = useRef<HTMLDivElement>(null);
  const stickBottomRef = useRef(true);

  useEffect(() => {
    originRef.current = { machineId: machine.id, sessionPaneId: session.pane_id };
  }, [machine.id, session.pane_id]);

  useEffect(() => {
    return () => window.clearTimeout(copyTimerRef.current);
  }, []);

  const shellPanes = useMemo(() => {
    const fromFleet = project.sessions
      .filter((s) => !s.archived && (!s.agent || s.pane_id === session.pane_id))
      .map((s) => ({ pane_id: s.pane_id, title: s.title, agent: s.agent }));
    const knownIds = new Set(fromFleet.map((s) => s.pane_id));
    const extras = pendingShells
      .filter((p) => !knownIds.has(p.pane_id))
      .map((p) => ({ pane_id: p.pane_id, title: p.title, agent: "" }));
    return [...fromFleet, ...extras];
  }, [project.sessions, session.pane_id, pendingShells]);

  // Fleet 快照纳入新建 Shell 后自动清理临时占位项
  useEffect(() => {
    const fleetIds = new Set(project.sessions.map((s) => s.pane_id));
    setPendingShells((prev) => {
      const next = prev.filter((p) => !fleetIds.has(p.pane_id));
      return next.length === prev.length ? prev : next;
    });
  }, [project.sessions]);

  useEffect(() => {
    setTargetPaneId(session.pane_id);
    setPendingShells([]);
    lastRevRef.current = -1;
    lastTextRef.current = "";
    setRawAnsi("");
    setScreenLoadedFor("");
    setError("");
  }, [machine.id, session.pane_id]);

  // 若选中的辅助终端被关闭（且不在刚刚新建的占位列表中），自动切回当前会话窗格
  useEffect(() => {
    if (targetPaneId !== session.pane_id && !shellPanes.some((s) => s.pane_id === targetPaneId)) {
      setTargetPaneId(session.pane_id);
    }
  }, [shellPanes, targetPaneId, session.pane_id]);

  const paneKey = `${machine.id}/${targetPaneId}`;
  const inputText = draftsByPane[paneKey] ?? "";
  const setCurrentDraft = (next: string) => {
    setDraftsByPane((prev) => ({ ...prev, [paneKey]: next }));
  };

  useEffect(() => {
    if (!active || !machine.online || !targetPaneId) return;
    let alive = true;
    let inFlight = false;
    const boundKey = `${machine.id}/${targetPaneId}`;
    lastRevRef.current = -1;
    lastTextRef.current = "";
    setRawAnsi("");
    setScreenLoadedFor("");
    setError("");
    const pull = () => {
      if (inFlight) return;
      inFlight = true;
      void api
        .screen(machine.id, targetPaneId, 200, "ansi")
        .then((res) => {
          if (!alive) return;
          const rev = res.revision ?? 0;
          const nextText = res.text || "";
          if (rev > 0 && rev === lastRevRef.current) {
            setScreenLoadedFor(boundKey);
            return;
          }
          if (rev <= 0 && lastRevRef.current === 0 && nextText === lastTextRef.current) {
            setScreenLoadedFor(boundKey);
            return;
          }
          lastRevRef.current = rev;
          lastTextRef.current = nextText;
          setRawAnsi(nextText);
          setScreenLoadedFor(boundKey);
          setError("");
        })
        .catch((err) => {
          if (alive) setError(err instanceof Error ? err.message : String(err));
        })
        .finally(() => {
          inFlight = false;
        });
    };
    pull();
    const id = window.setInterval(pull, 650);
    return () => {
      alive = false;
      window.clearInterval(id);
    };
  }, [api, active, machine.id, machine.online, targetPaneId]);

  const parsedLines = useMemo(() => parseAnsiLines(rawAnsi), [rawAnsi]);

  useEffect(() => {
    const el = viewportRef.current;
    if (!el || !stickBottomRef.current) return;
    el.scrollTop = el.scrollHeight;
  }, [parsedLines]);

  const sendKeys = async (keys: string[]) => {
    if (!machine.online || !targetPaneId) return;
    setSending(true);
    try {
      await api.sendKeys(machine.id, targetPaneId, keys);
      lastRevRef.current = -1;
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setSending(false);
    }
  };

  const handleSendInput = async () => {
    if (!machine.online || !targetPaneId || sending) return;
    const boundKey = paneKey;
    const boundPane = targetPaneId;
    const boundMachine = machine.id;
    const text = inputText;
    setSending(true);
    setDraftsByPane((prev) => ({ ...prev, [boundKey]: "" }));
    try {
      await api.sendTerminalInput(boundMachine, boundPane, text, true);
      lastRevRef.current = -1;
    } catch (err) {
      setDraftsByPane((prev) => ({ ...prev, [boundKey]: text }));
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setSending(false);
    }
  };

  const handleNewShell = async () => {
    if (!machine.online || creating) return;
    const origMachine = machine.id;
    const origSession = session.pane_id;
    setCreating(true);
    setError("");
    try {
      const count = shellPanes.filter((s) => !s.agent).length + 1;
      const title = `终端 ${count}`;
      const created = await api.createShellPane(origMachine, project.workspace_id, project.cwd, title);
      if (originRef.current.machineId !== origMachine || originRef.current.sessionPaneId !== origSession) {
        onFleetChanged();
        return;
      }
      // 立即登记新建窗格，避免 Fleet 异步刷新前被当成已关闭而跳回 Agent
      setPendingShells((prev) => [...prev, { pane_id: created.pane_id, title: created.title || title }]);
      setTargetPaneId(created.pane_id);
      lastRevRef.current = -1;
      onFleetChanged();
    } catch (err) {
      if (originRef.current.machineId === origMachine && originRef.current.sessionPaneId === origSession) {
        setError(err instanceof Error ? err.message : String(err));
      }
    } finally {
      setCreating(false);
    }
  };

  const handleCloseShell = async (paneId: string) => {
    if (paneId === session.pane_id) return;
    try {
      await api.closeSession(machine.id, paneId);
      setPendingShells((prev) => prev.filter((p) => p.pane_id !== paneId));
      setDraftsByPane((prev) => {
        const next = { ...prev };
        delete next[`${machine.id}/${paneId}`];
        return next;
      });
      if (targetPaneId === paneId) setTargetPaneId(session.pane_id);
      onFleetChanged();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    }
  };

  const handleViewportKeyDown = (ev: ReactKeyboardEvent<HTMLDivElement>) => {
    if (sending) return;
    if (ev.ctrlKey && !ev.metaKey && !ev.altKey && ev.key.toLowerCase() === "c") {
      if (window.getSelection()?.toString()) return;
      ev.preventDefault();
      void sendKeys(["ctrl+c"]);
      return;
    }
    const keyMap: Record<string, string> = {
      Escape: "esc",
      ArrowUp: "up",
      ArrowDown: "down",
      Enter: "enter",
      Tab: ev.shiftKey ? "shift+tab" : "tab",
    };
    const mapped = keyMap[ev.key];
    if (mapped) {
      ev.preventDefault();
      void sendKeys([mapped]);
    }
  };

  if (!machine.online) {
    return <p className="herdr-wb-state is-error">机器「{machine.label}」离线，无法连接终端。</p>;
  }

  const isCurrentScreenReady = screenLoadedFor === paneKey;

  return (
    <div className="herdr-wb-term">
      <header className="herdr-wb-subbar herdr-wb-term-head">
        <div className="herdr-wb-term-panes" role="tablist" aria-label="工作区终端列表">
          {shellPanes.map((pane) => {
            const isMain = pane.pane_id === session.pane_id;
            const isSel = pane.pane_id === targetPaneId;
            return (
              <span key={pane.pane_id} className={`herdr-wb-term-chip${isSel ? " is-active" : ""}`}>
                <button
                  type="button"
                  role="tab"
                  aria-selected={isSel}
                  className="herdr-wb-term-chip-btn"
                  onClick={() => setTargetPaneId(pane.pane_id)}
                >
                  {isMain ? "Agent 屏幕镜像" : pane.title || "Shell"}
                </button>
                {!isMain ? (
                  <button
                    type="button"
                    className="herdr-wb-term-chip-x"
                    title="关闭此终端"
                    aria-label="关闭此终端"
                    onClick={() => void handleCloseShell(pane.pane_id)}
                  >
                    ×
                  </button>
                ) : null}
              </span>
            );
          })}
          <button
            type="button"
            className="herdr-wb-text-btn"
            disabled={creating}
            title={`在 ${machine.label} · ${project.label} 新建独立 Shell 终端`}
            onClick={() => void handleNewShell()}
          >
            {creating ? "创建中…" : "+ 新建终端"}
          </button>
        </div>

        <div className="herdr-wb-subbar-right">
          <button
            type="button"
            className={`herdr-wb-text-btn${wrap ? " is-active" : ""}`}
            title={wrap ? "当前：适应窗口换行" : "当前：原始宽度横滚"}
            onClick={() => setWrap((v) => !v)}
          >
            {wrap ? "换行" : "原宽"}
          </button>
          <button
            type="button"
            className="herdr-wb-icon-btn"
            title="缩小文字"
            aria-label="缩小文字"
            onClick={() => setFontSize((n) => Math.max(10, n - 1))}
          >
            A-
          </button>
          <button
            type="button"
            className="herdr-wb-icon-btn"
            title="放大文字"
            aria-label="放大文字"
            onClick={() => setFontSize((n) => Math.min(16, n + 1))}
          >
            A+
          </button>
          <button
            type="button"
            className="herdr-wb-text-btn"
            onClick={() => {
              const plain = parsedLines.map((ln) => ln.map((s) => s.text).join("")).join("\n");
              void copyText(plain).then((ok) => {
                if (!ok) return;
                setCopied(true);
                window.clearTimeout(copyTimerRef.current);
                copyTimerRef.current = window.setTimeout(() => setCopied(false), 1500);
              });
            }}
          >
            {copied ? "已复制" : "复制"}
          </button>
        </div>
      </header>

      {error ? <p className="herdr-wb-state is-error">{error}</p> : null}

      <div
        ref={viewportRef}
        tabIndex={0}
        className={`herdr-wb-term-viewport${wrap ? " is-wrap" : ""}`}
        style={{ fontSize: `${fontSize}px` }}
        aria-label="Herdr 终端屏幕镜像（聚焦后可用 Esc、Ctrl+C、Tab、方向键直接控制）"
        onKeyDown={handleViewportKeyDown}
        onScroll={(ev) => {
          const el = ev.currentTarget;
          stickBottomRef.current = el.scrollHeight - el.scrollTop - el.clientHeight < 36;
        }}
      >
        {!isCurrentScreenReady ? (
          <span className="herdr-wb-term-empty">正在读取窗格屏幕…</span>
        ) : parsedLines.length === 0 ? (
          <span className="herdr-wb-term-empty">（终端暂无输出）</span>
        ) : (
          parsedLines.map((segs, lineIdx) => (
            <div key={lineIdx} className="herdr-wb-term-line">
              {segs.length === 0
                ? "\u00a0"
                : segs.map((seg, segIdx) => (
                    <span
                      key={segIdx}
                      style={{
                        color: seg.fg,
                        backgroundColor: seg.bg,
                        fontWeight: seg.bold ? 600 : undefined,
                        opacity: seg.dim ? 0.65 : undefined,
                        fontStyle: seg.italic ? "italic" : undefined,
                        textDecoration: seg.underline ? "underline" : undefined,
                      }}
                    >
                      {seg.text}
                    </span>
                  ))}
            </div>
          ))
        )}
      </div>

      <footer className="herdr-wb-term-footer">
        <div className="herdr-wb-term-keys" role="toolbar" aria-label="快捷控制键">
          {[
            { label: "Esc", keys: ["esc"] },
            { label: "Ctrl+C", keys: ["ctrl+c"] },
            { label: "Tab", keys: ["tab"] },
            { label: "⇧Tab", keys: ["shift+tab"] },
            { label: "↑", keys: ["up"] },
            { label: "↓", keys: ["down"] },
            { label: "Enter", keys: ["enter"] },
          ].map((item) => (
            <button
              key={item.label}
              type="button"
              className="herdr-wb-key-btn"
              disabled={sending}
              onClick={() => void sendKeys(item.keys)}
            >
              {item.label}
            </button>
          ))}
        </div>
        <form
          className="herdr-wb-term-form"
          onSubmit={(ev) => {
            ev.preventDefault();
            void handleSendInput();
          }}
        >
          <input
            type="text"
            value={inputText}
            placeholder={
              targetPaneId === session.pane_id
                ? "Herdr 屏幕镜像 · 向当前 Agent 窗格发送单行输入并回车…"
                : "Herdr 辅助 Shell · 输入命令并回车（支持上方控制键）…"
            }
            aria-label="终端输入"
            disabled={sending || !isCurrentScreenReady}
            onChange={(ev) => setCurrentDraft(ev.target.value)}
          />
          <button type="submit" className="herdr-wb-term-send" disabled={sending || !isCurrentScreenReady}>
            发送
          </button>
        </form>
      </footer>
    </div>
  );
}

import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type CSSProperties, type ReactNode } from "react";
import { createPortal } from "react-dom";
import type { FleetSnapshot, HerdrMachineMeta, ModelCatalog, SessionSettings } from "./types";

export interface NewSessionSelection {
  machineId: string;
  workspaceId: string;
  cwd: string;
  worktreeBranch: string;
  agentKind: string;
  model: string;
  effort: string;
  permission: "ask" | "auto";
}

const RUNNER_LABELS: Record<string, string> = {
  codex: "Codex",
  agy: "Antigravity",
  claude: "Claude Code",
  opencode: "OpenCode",
};

const EFFORT_LABELS: Record<string, string> = {
  none: "关",
  minimal: "极低",
  low: "低",
  medium: "中",
  high: "高",
  xhigh: "极高",
  max: "最大",
  ultra: "极致",
};

const problemLabels: Partial<Record<ModelCatalog["state"], string>> = {
  missing: "这台机器未安装此运行器",
  login_required: "请先登录这台机器上的运行器",
  unavailable: "读取可用模型失败",
  unsupported: "此运行器未暴露模型列表，使用默认模型",
};

export const catalogProblem = (catalog: ModelCatalog | null) =>
  catalog ? (problemLabels[catalog.state] ?? "") : "正在读取模型…";

export function runnerDisplayName(runner: string): string {
  const key = runner.trim().toLowerCase();
  return RUNNER_LABELS[key] ?? (runner || "运行器");
}

function effortLabel(effort: string): string {
  return EFFORT_LABELS[effort.trim().toLowerCase()] ?? effort;
}

function ChevronDown() {
  return (
    <svg className="herdr-pill-chevron" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.75" aria-hidden="true">
      <path d="M4.25 6.25 8 10l3.75-3.75" strokeLinecap="round" strokeLinejoin="round" />
    </svg>
  );
}

function CheckMark() {
  return (
    <svg className="herdr-pop-check" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="2" aria-hidden="true">
      <path d="M3.5 8.5 6.5 11.5 12.5 4.8" strokeLinecap="round" strokeLinejoin="round" />
    </svg>
  );
}

function RefreshGlyph() {
  return (
    <svg viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.6" aria-hidden="true">
      <path d="M13.5 8a5.5 5.5 0 1 1-1.6-3.9L13.5 5.6" strokeLinecap="round" strokeLinejoin="round" />
      <path d="M13.5 2.5v3.1h-3.1" strokeLinecap="round" strokeLinejoin="round" />
    </svg>
  );
}

function FolderGlyph() {
  return (
    <svg className="herdr-pill-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.75" aria-hidden="true">
      <path d="M3 7.5A2.5 2.5 0 0 1 5.5 5H10l2 2h6.5A2.5 2.5 0 0 1 21 9.5v8a2.5 2.5 0 0 1-2.5 2.5h-13A2.5 2.5 0 0 1 3 17.5Z" />
    </svg>
  );
}

/**
 * 锚定在触发钮上方的 Paper & Ink 浮层（对齐 Akashic ModelCapsulePicker 的 useFixedPanelStyle）。
 * 支持视口边界钳制、点击外部关闭与 Esc 归还焦点。
 */
function AnchoredPopover({
  open,
  anchorRef,
  onClose,
  label,
  width,
  children,
}: {
  open: boolean;
  anchorRef: React.RefObject<HTMLElement | null>;
  onClose: () => void;
  label: string;
  width: number;
  children: ReactNode;
}) {
  const panelRef = useRef<HTMLDivElement>(null);
  const [style, setStyle] = useState<CSSProperties | null>(null);

  const reposition = useCallback(() => {
    const anchor = anchorRef.current;
    if (!anchor) return;
    const rect = anchor.getBoundingClientRect();
    const vw = window.innerWidth;
    const vh = window.innerHeight;
    const pad = 12;
    const clampedW = Math.min(width, vw - pad * 2);
    const spaceAbove = rect.top - pad - 8;
    const spaceBelow = vh - rect.bottom - pad - 8;
    const openBelow = spaceAbove < 210 && spaceBelow > spaceAbove;
    let left = rect.left;
    if (left + clampedW > vw - pad) left = vw - pad - clampedW;
    if (left < pad) left = pad;

    if (openBelow) {
      setStyle({
        position: "fixed",
        left,
        top: rect.bottom + 8,
        width: clampedW,
        maxHeight: Math.max(180, Math.min(420, spaceBelow)),
      });
    } else {
      setStyle({
        position: "fixed",
        left,
        bottom: vh - rect.top + 8,
        width: clampedW,
        maxHeight: Math.max(180, Math.min(420, spaceAbove)),
      });
    }
  }, [anchorRef, width]);

  useLayoutEffect(() => {
    if (!open) return;
    reposition();
  }, [open, reposition]);

  useEffect(() => {
    if (!open) return;
    const onPointerDown = (ev: MouseEvent) => {
      const target = ev.target instanceof Node ? ev.target : null;
      if (!target) return;
      if (panelRef.current?.contains(target) || anchorRef.current?.contains(target)) return;
      onClose();
    };
    const onKeyDown = (ev: KeyboardEvent) => {
      if (ev.key === "Escape") {
        ev.preventDefault();
        ev.stopPropagation();
        onClose();
        anchorRef.current?.focus({ preventScroll: true });
      }
    };
    const onScroll = (ev: Event) => {
      if (panelRef.current && ev.target instanceof Node && panelRef.current.contains(ev.target)) return;
      reposition();
    };
    window.addEventListener("mousedown", onPointerDown, true);
    window.addEventListener("keydown", onKeyDown, true);
    window.addEventListener("resize", reposition);
    document.addEventListener("scroll", onScroll, { capture: true, passive: true });
    return () => {
      window.removeEventListener("mousedown", onPointerDown, true);
      window.removeEventListener("keydown", onKeyDown, true);
      window.removeEventListener("resize", reposition);
      document.removeEventListener("scroll", onScroll, true);
    };
  }, [open, onClose, anchorRef, reposition]);

  if (!open || !style) return null;
  // 必须挂载在带 [data-akashic-style] 作用域的 .herdr-root 内，否则插件隔离样式表不会命中浮层！
  const portalTarget = anchorRef.current?.closest(".herdr-root") ?? document.body;
  return createPortal(
    <div
      ref={panelRef}
      className="herdr-popover"
      role="dialog"
      aria-label={label}
      style={style}
      onMouseDown={(ev) => ev.stopPropagation()}
    >
      {children}
    </div>,
    portalTarget,
  );
}

/** 独立推理强度档位钮（对齐 design.md §3.9：仅在当前模型支持推理时出现）。 */
function EffortPill({
  efforts,
  value,
  defaultEffort,
  disabled,
  onSelect,
}: {
  efforts: readonly string[];
  value: string;
  defaultEffort?: string;
  disabled?: boolean;
  onSelect: (effort: string) => void;
}) {
  const [open, setOpen] = useState(false);
  const triggerRef = useRef<HTMLButtonElement>(null);
  if (!efforts.length) return null;
  const shown = value || defaultEffort || "";
  const label = shown ? effortLabel(shown) : "默认";

  return (
    <>
      <button
        ref={triggerRef}
        type="button"
        className={`herdr-composer-pill herdr-effort-pill${open ? " is-open" : ""}`}
        aria-haspopup="listbox"
        aria-expanded={open}
        aria-label={`推理强度：${label}`}
        title="推理强度"
        disabled={disabled}
        onClick={() => setOpen((v) => !v)}
      >
        <span>{label}</span>
        <ChevronDown />
      </button>
      <AnchoredPopover open={open} anchorRef={triggerRef} onClose={() => setOpen(false)} label="选择推理强度" width={144}>
        <div className="herdr-pop-list" role="listbox" aria-label="推理强度">
          {efforts.map((eff) => {
            const active = (value || defaultEffort || "") === eff;
            return (
              <button
                key={eff}
                type="button"
                role="option"
                aria-selected={active}
                className={`herdr-pop-row${active ? " is-selected" : ""}`}
                onClick={() => {
                  onSelect(eff);
                  setOpen(false);
                }}
              >
                <span className="herdr-pop-row-main">{effortLabel(eff)}</span>
                {active ? <CheckMark /> : null}
              </button>
            );
          })}
        </div>
      </AnchoredPopover>
    </>
  );
}

/** 新建会话工具行：[📁 机器 · 项目 ⌄]  [Codex · 模型 ⌄]  [推理档位 ⌄] */
export function HerdrTools({
  fleet,
  catalog,
  selection,
  change,
  addProject,
  openMachines,
  refresh,
}: {
  fleet: FleetSnapshot | null;
  catalog: ModelCatalog | null;
  selection: NewSessionSelection;
  change(next: NewSessionSelection): void;
  addProject(machine: HerdrMachineMeta): void;
  openMachines(): void;
  refresh(): void;
}) {
  const [scopeOpen, setScopeOpen] = useState(false);
  const [modelOpen, setModelOpen] = useState(false);
  const [search, setSearch] = useState("");
  const scopeBtnRef = useRef<HTMLButtonElement>(null);
  const modelBtnRef = useRef<HTMLButtonElement>(null);

  const machines = fleet?.machines ?? [];
  const harnesses = fleet?.harnesses ?? [];
  const machine = machines.find(({ id }) => id === selection.machineId) ?? machines[0];
  const project = machine?.projects.find(({ workspace_id }) => workspace_id === selection.workspaceId);
  const harness = harnesses.find(({ id }) => id === selection.agentKind);
  const selectedModel = catalog?.models.find(({ id }) => id === selection.model);
  const efforts = selectedModel?.efforts?.length ? selectedModel.efforts : (harness?.efforts ?? []);

  const scopeText = useMemo(() => {
    const mLabel = machine?.label || "本机";
    const pLabel = project?.label || (selection.cwd ? selection.cwd.split("/").filter(Boolean).at(-1) : "默认目录");
    const wt = selection.worktreeBranch.trim();
    return wt ? `${mLabel} · ${pLabel} (${wt})` : `${mLabel} · ${pLabel}`;
  }, [machine, project, selection.cwd, selection.worktreeBranch]);

  const modelText = useMemo(() => {
    const hLabel = harness?.label || runnerDisplayName(selection.agentKind);
    if (selectedModel?.label) return `${hLabel} · ${selectedModel.label}`;
    return hLabel;
  }, [harness, selection.agentKind, selectedModel]);

  const filteredModels = useMemo(() => {
    const list = catalog?.models ?? [];
    const q = search.trim().toLowerCase();
    if (!q) return list;
    return list.filter((m) => m.label.toLowerCase().includes(q) || m.id.toLowerCase().includes(q) || m.note.toLowerCase().includes(q));
  }, [catalog, search]);

  return (
    <div className="herdr-composer-tools">
      <button
        ref={scopeBtnRef}
        type="button"
        className={`herdr-composer-pill herdr-scope-pill${scopeOpen ? " is-open" : ""}`}
        aria-haspopup="dialog"
        aria-expanded={scopeOpen}
        title="选择机器、项目目录、Worktree 与权限"
        onClick={() => { setModelOpen(false); setScopeOpen((v) => !v); }}
      >
        <FolderGlyph />
        <span className="herdr-pill-text">{scopeText}</span>
        {selection.permission === "auto" ? <span className="herdr-pill-dot" title="自动批准" /> : null}
        <ChevronDown />
      </button>

      <AnchoredPopover open={scopeOpen} anchorRef={scopeBtnRef} onClose={() => setScopeOpen(false)} label="选择机器与项目" width={340}>
        <div className="herdr-pop-section">
          <div className="herdr-pop-section-head">
            <span>机器</span>
            <button type="button" className="herdr-pop-link" onClick={() => { setScopeOpen(false); openMachines(); }}>管理</button>
          </div>
          <div className="herdr-pop-chips" role="radiogroup" aria-label="目标机器">
            {machines.map((m) => {
              const active = m.id === selection.machineId;
              return (
                <button
                  key={m.id}
                  type="button"
                  role="radio"
                  aria-checked={active}
                  className={`herdr-pop-chip${active ? " is-active" : ""}${!m.online ? " is-offline" : ""}`}
                  onClick={() => {
                    const firstProj = m.projects[0];
                    change({
                      ...selection,
                      machineId: m.id,
                      workspaceId: firstProj?.workspace_id ?? "",
                      cwd: firstProj?.cwd ?? "",
                      worktreeBranch: "",
                      model: "",
                      effort: "",
                    });
                  }}
                >
                  <span>{m.label}</span>
                  {!m.online ? <span className="herdr-pop-chip-sub">离线</span> : null}
                </button>
              );
            })}
          </div>
        </div>

        <div className="herdr-pop-section">
          <div className="herdr-pop-section-head">
            <span>项目目录</span>
            {machine ? (
              <button type="button" className="herdr-pop-link" onClick={() => { setScopeOpen(false); addProject(machine); }}>
                浏览目录…
              </button>
            ) : null}
          </div>
          <div className="herdr-pop-list" role="listbox" aria-label="项目目录">
            {(machine?.projects ?? []).map((p) => {
              const active = p.workspace_id === selection.workspaceId;
              return (
                <button
                  key={p.workspace_id}
                  type="button"
                  role="option"
                  aria-selected={active}
                  className={`herdr-pop-row${active ? " is-selected" : ""}`}
                  onClick={() => {
                    change({ ...selection, workspaceId: p.workspace_id, cwd: p.cwd, worktreeBranch: "" });
                    setScopeOpen(false);
                  }}
                >
                  <span className="herdr-pop-row-copy">
                    <span className="herdr-pop-row-main">{p.label}</span>
                    <span className="herdr-pop-row-sub">{p.cwd}</span>
                  </span>
                  {active ? <CheckMark /> : null}
                </button>
              );
            })}
            <button
              type="button"
              role="option"
              aria-selected={!selection.workspaceId}
              className={`herdr-pop-row${!selection.workspaceId ? " is-selected" : ""}`}
              onClick={() => {
                change({ ...selection, workspaceId: "", cwd: "", worktreeBranch: "" });
                setScopeOpen(false);
              }}
            >
              <span className="herdr-pop-row-main">默认目录</span>
              {!selection.workspaceId ? <CheckMark /> : null}
            </button>
          </div>
        </div>

        <div className="herdr-pop-section herdr-pop-options">
          {selection.workspaceId ? (
            <label className="herdr-pop-field">
              <span>Worktree 分支</span>
              <input
                type="text"
                value={selection.worktreeBranch}
                placeholder="留空直接使用原目录"
                onChange={(ev) => change({ ...selection, worktreeBranch: ev.target.value })}
              />
            </label>
          ) : null}
          <div className="herdr-pop-inline-row">
            <span className="herdr-pop-field-label">权限模式</span>
            <div className="herdr-pop-segment" role="radiogroup" aria-label="权限模式">
              <button
                type="button"
                role="radio"
                aria-checked={selection.permission === "ask"}
                className={selection.permission === "ask" ? "is-active" : ""}
                onClick={() => change({ ...selection, permission: "ask" })}
              >
                操作前确认
              </button>
              <button
                type="button"
                role="radio"
                aria-checked={selection.permission === "auto"}
                className={selection.permission === "auto" ? "is-active" : ""}
                onClick={() => change({ ...selection, permission: "auto" })}
              >
                自动批准
              </button>
            </div>
          </div>
        </div>
      </AnchoredPopover>

      <button
        ref={modelBtnRef}
        type="button"
        className={`herdr-composer-pill herdr-model-pill${modelOpen ? " is-open" : ""}`}
        aria-haspopup="dialog"
        aria-expanded={modelOpen}
        title="选择运行器与模型"
        onClick={() => { setScopeOpen(false); setSearch(""); setModelOpen((v) => !v); }}
      >
        <span className="herdr-pill-text">{modelText}</span>
        <ChevronDown />
      </button>

      <AnchoredPopover open={modelOpen} anchorRef={modelBtnRef} onClose={() => setModelOpen(false)} label="选择运行器与模型" width={420}>
        <div className="herdr-model-picker-grid">
          <div className="herdr-model-picker-rail" role="tablist" aria-label="运行器">
            {harnesses.map((h) => {
              const active = h.id === selection.agentKind;
              return (
                <button
                  key={h.id}
                  type="button"
                  role="tab"
                  aria-selected={active}
                  className={`herdr-model-rail-item${active ? " is-active" : ""}`}
                  onClick={() => {
                    change({ ...selection, agentKind: h.id, model: "", effort: "" });
                    setSearch("");
                  }}
                >
                  <span>{h.label}</span>
                </button>
              );
            })}
          </div>
          <div className="herdr-model-picker-body">
            <div className="herdr-pop-search-bar">
              <input
                type="search"
                className="herdr-pop-search-input"
                placeholder="搜索模型…"
                aria-label="搜索模型"
                value={search}
                onChange={(ev) => setSearch(ev.target.value)}
              />
              <button type="button" className="herdr-pop-icon-btn" title="刷新实时模型目录" aria-label="刷新实时模型目录" onClick={refresh}>
                <RefreshGlyph />
              </button>
            </div>
            <div className="herdr-pop-list" role="listbox" aria-label="可用模型">
              <button
                type="button"
                role="option"
                aria-selected={!selection.model}
                className={`herdr-pop-row${!selection.model ? " is-selected" : ""}`}
                onClick={() => {
                  change({ ...selection, model: "", effort: "" });
                  setModelOpen(false);
                }}
              >
                <span className="herdr-pop-row-copy">
                  <span className="herdr-pop-row-main">跟随运行器默认</span>
                  <span className="herdr-pop-row-sub">使用目标机器上的默认模型配置</span>
                </span>
                {!selection.model ? <CheckMark /> : null}
              </button>
              {catalog?.state === "ready" ? (
                filteredModels.length ? filteredModels.map((m) => {
                  const active = m.id === selection.model;
                  return (
                    <button
                      key={m.id}
                      type="button"
                      role="option"
                      aria-selected={active}
                      className={`herdr-pop-row${active ? " is-selected" : ""}`}
                      onClick={() => {
                        change({ ...selection, model: m.id, effort: "" });
                        setModelOpen(false);
                      }}
                    >
                      <span className="herdr-pop-row-copy">
                        <span className="herdr-pop-row-main">{m.label}</span>
                        {m.label !== m.id || m.note ? (
                          <span className="herdr-pop-row-sub">{m.note || m.id}</span>
                        ) : null}
                      </span>
                      {active ? <CheckMark /> : null}
                    </button>
                  );
                }) : <p className="herdr-pop-empty">没有匹配的模型</p>
              ) : (
                <p className="herdr-pop-empty" role="status">{catalogProblem(catalog)}</p>
              )}
            </div>
          </div>
        </div>
      </AnchoredPopover>

      <EffortPill
        efforts={efforts}
        value={selection.effort}
        defaultEffort={selectedModel?.default_effort}
        onSelect={(effort) => change({ ...selection, effort })}
      />
    </div>
  );
}

/** 已有会话工具行：显示真实运行器与当前模型，支持 Codex / Agy / Claude 在线切换模型与推理档位。 */
export function HerdrPaneModel({
  catalog,
  runner,
  model,
  effort,
  settings,
  disabled,
  switching,
  refresh,
  apply,
}: {
  catalog: ModelCatalog | null;
  runner: string;
  model: string;
  effort: string;
  settings?: SessionSettings;
  disabled: boolean;
  switching: boolean;
  refresh(): void;
  apply(model: string, effort: string): Promise<void>;
}) {
  const [open, setOpen] = useState(false);
  const [search, setSearch] = useState("");
  const [error, setError] = useState("");
  const triggerRef = useRef<HTMLButtonElement>(null);

  const normalizedRunner = runner.trim().toLowerCase();
  const canSwitch = normalizedRunner === "codex" || normalizedRunner === "agy" || normalizedRunner === "claude";

  const activeModelId = model || settings?.model || "";
  const activeEffort = effort || settings?.effort || "";
  const matchedModel = useMemo(() => {
    if (!catalog?.models.length) return undefined;
    if (activeModelId) {
      const byId = catalog.models.find((m) => m.id.toLowerCase() === activeModelId.toLowerCase());
      if (byId) return byId;
    }
    if (settings?.model_label) {
      const target = settings.model_label.toLowerCase();
      return catalog.models.find((m) => m.label.toLowerCase() === target);
    }
    return undefined;
  }, [catalog, activeModelId, settings?.model_label]);

  const modelDisplay = matchedModel?.label || settings?.model_label || activeModelId;
  const triggerText = switching
    ? "正在切换模型…"
    : modelDisplay
      ? `${runnerDisplayName(normalizedRunner)} · ${modelDisplay}`
      : runnerDisplayName(normalizedRunner);

  const filteredModels = useMemo(() => {
    const list = catalog?.models ?? [];
    const q = search.trim().toLowerCase();
    if (!q) return list;
    return list.filter((m) => m.label.toLowerCase().includes(q) || m.id.toLowerCase().includes(q) || m.note.toLowerCase().includes(q));
  }, [catalog, search]);

  const handleApply = async (nextModelId: string, nextEffort: string) => {
    setError("");
    try {
      await apply(nextModelId, nextEffort);
      setOpen(false);
    } catch (issue: unknown) {
      setError(issue instanceof Error ? issue.message : String(issue));
    }
  };

  if (!canSwitch) {
    return (
      <div className="herdr-composer-tools">
        <span className="herdr-composer-pill is-static" title="当前运行器">
          <span className="herdr-pill-text">{triggerText}</span>
        </span>
      </div>
    );
  }

  const supportedEfforts = normalizedRunner === "codex"
    ? (matchedModel?.efforts?.length ? matchedModel.efforts : ["low", "medium", "high", "xhigh", "max", "ultra"])
    : [];

  return (
    <div className="herdr-composer-tools">
      <button
        ref={triggerRef}
        type="button"
        className={`herdr-composer-pill herdr-model-pill${open ? " is-open" : ""}`}
        aria-haspopup="dialog"
        aria-expanded={open}
        title={disabled ? "等待当前回复结束后可切换模型" : "切换当前会话模型"}
        disabled={switching}
        onClick={() => { setError(""); setSearch(""); setOpen((v) => !v); }}
      >
        <span className="herdr-pill-text">{triggerText}</span>
        <ChevronDown />
      </button>

      <AnchoredPopover open={open} anchorRef={triggerRef} onClose={() => setOpen(false)} label="切换当前会话模型" width={340}>
        <div className="herdr-pop-search-bar">
          <input
            type="search"
            className="herdr-pop-search-input"
            placeholder={`搜索 ${runnerDisplayName(normalizedRunner)} 模型…`}
            aria-label="搜索模型"
            value={search}
            onChange={(ev) => setSearch(ev.target.value)}
          />
          <button type="button" className="herdr-pop-icon-btn" title="刷新模型目录" aria-label="刷新模型目录" onClick={refresh}>
            <RefreshGlyph />
          </button>
        </div>
        {error ? <p className="herdr-pop-error" role="alert">{error}</p> : null}
        {disabled ? <p className="herdr-pop-hint" role="status">请等待本轮回复结束后再切换模型</p> : null}
        <div className="herdr-pop-list" role="listbox" aria-label="切换模型">
          {catalog?.state === "ready" ? (
            filteredModels.length ? filteredModels.map((m) => {
              const isCurrent = matchedModel?.id === m.id || (Boolean(activeModelId) && m.id === activeModelId);
              return (
                <button
                  key={m.id}
                  type="button"
                  role="option"
                  aria-selected={isCurrent}
                  disabled={disabled || switching}
                  className={`herdr-pop-row${isCurrent ? " is-selected" : ""}`}
                  onClick={() => void handleApply(m.id, normalizedRunner === "codex" ? (activeEffort || m.default_effort || "") : "")}
                >
                  <span className="herdr-pop-row-copy">
                    <span className="herdr-pop-row-main">{m.label}</span>
                    {m.label !== m.id || m.note ? (
                      <span className="herdr-pop-row-sub">{m.note || m.id}</span>
                    ) : null}
                  </span>
                  {isCurrent ? <CheckMark /> : null}
                </button>
              );
            }) : <p className="herdr-pop-empty">没有匹配的模型</p>
          ) : (
            <p className="herdr-pop-empty" role="status">{catalogProblem(catalog)}</p>
          )}
        </div>
      </AnchoredPopover>

      {normalizedRunner === "codex" && matchedModel ? (
        <EffortPill
          efforts={supportedEfforts}
          value={activeEffort}
          defaultEffort={matchedModel.default_effort}
          disabled={disabled || switching}
          onSelect={(nextEff) => void handleApply(matchedModel.id, nextEff)}
        />
      ) : null}
    </div>
  );
}

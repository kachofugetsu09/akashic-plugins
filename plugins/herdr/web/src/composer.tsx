/** Herdr 纸墨输入胶囊：空态与 Akashic 首页同源（Hero + Where 条 + 双栏 Harness/模型选单），会话态收敛为底栏。 */
import { useEffect, useMemo, useRef, useState, type ClipboardEvent, type DragEvent, type KeyboardEvent } from "react";
import type { HerdrApi } from "./api";
import type {
  FleetSnapshot,
  HarnessDescriptor,
  HerdrMachineMeta,
  HerdrProjectMeta,
  UploadedImage,
} from "./types";

function timeGreeting(): string {
  const h = new Date().getHours();
  if (h < 6) return "夜深了";
  if (h < 12) return "上午好";
  if (h < 18) return "下午好";
  return "晚上好";
}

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

export interface ComposerProps {
  mode: "hero" | "docked";
  api: HerdrApi;
  fleet: FleetSnapshot | null;
  selection: NewSessionSelection;
  onChangeSelection: (next: NewSessionSelection) => void;
  onOpenProjectPicker: (machine: HerdrMachineMeta) => void;
  activeMachineId: string;
  sessionStatus?: string;
  busy: boolean;
  onSend: (text: string, images: UploadedImage[]) => Promise<void>;
  onInterrupt?: () => void;
}

export function HerdrComposer(props: ComposerProps) {
  const {
    mode,
    api,
    fleet,
    selection,
    onChangeSelection,
    onOpenProjectPicker,
    activeMachineId,
    sessionStatus,
    busy,
    onSend,
    onInterrupt,
  } = props;

  const [text, setText] = useState("");
  const [images, setImages] = useState<UploadedImage[]>([]);
  const [uploading, setUploading] = useState(false);
  const [uploadErr, setUploadErr] = useState("");
  const [harnessMenuOpen, setHarnessMenuOpen] = useState(false);
  const [worktreeOpen, setWorktreeOpen] = useState(false);
  const fileInputRef = useRef<HTMLInputElement>(null);
  const menuRef = useRef<HTMLDivElement>(null);

  const machines = fleet?.machines ?? [];
  const harnesses = fleet?.harnesses ?? [];
  const selectedMachine = useMemo(
    () => machines.find((m) => m.id === selection.machineId) ?? machines[0] ?? null,
    [machines, selection.machineId],
  );
  const selectedProject: HerdrProjectMeta | null = useMemo(() => {
    if (!selectedMachine) return null;
    return selectedMachine.projects.find((p) => p.workspace_id === selection.workspaceId) ?? selectedMachine.projects[0] ?? null;
  }, [selectedMachine, selection.workspaceId]);

  const selectedHarness: HarnessDescriptor | null = useMemo(
    () => harnesses.find((h) => h.id === selection.agentKind) ?? harnesses[0] ?? null,
    [harnesses, selection.agentKind],
  );

  useEffect(() => {
    if (!harnessMenuOpen) return;
    const onDocClick = (ev: MouseEvent) => {
      if (menuRef.current && !menuRef.current.contains(ev.target as Node)) setHarnessMenuOpen(false);
    };
    document.addEventListener("mousedown", onDocClick);
    return () => document.removeEventListener("mousedown", onDocClick);
  }, [harnessMenuOpen]);

  const uploadMachineId = mode === "hero" ? (selectedMachine?.id ?? "local") : activeMachineId;
  const uploadMachineRef = useRef(uploadMachineId);

  useEffect(() => {
    if (uploadMachineRef.current !== uploadMachineId) {
      uploadMachineRef.current = uploadMachineId;
      setImages((prev) => prev.filter((img) => img.machine_id === uploadMachineId));
    }
  }, [uploadMachineId]);

  const uploadFiles = async (files: FileList | File[]) => {
    const list = Array.from(files).filter((f) => f.type.startsWith("image/"));
    if (list.length === 0) return;
    const targetMachine = uploadMachineId;
    setUploading(true);
    setUploadErr("");
    try {
      const next: UploadedImage[] = [];
      for (const file of list) {
        const res = await api.uploadImage(targetMachine, file);
        const previewUrl = await api.loadImageUrl(res.machine_id, res.path);
        next.push({
          path: res.path,
          machine_id: res.machine_id,
          name: file.name || "图片",
          previewUrl,
        });
      }
      if (uploadMachineRef.current === targetMachine) {
        setImages((prev) => [...prev, ...next]);
      }
    } catch (e) {
      setUploadErr(e instanceof Error ? e.message : String(e));
    } finally {
      setUploading(false);
    }
  };

  const submit = async () => {
    const validImgs = images.filter((img) => img.machine_id === uploadMachineId);
    if (busy || uploading || (!text.trim() && validImgs.length === 0)) return;
    const draft = text;
    const draftImgs = validImgs;
    setText("");
    setImages([]);
    try {
      await onSend(draft, draftImgs);
    } catch (e) {
      setText((cur) => (cur ? cur : draft));
      setImages((cur) => (cur.length ? cur : draftImgs));
      setUploadErr(e instanceof Error ? e.message : String(e));
    }
  };

  const onKeyDown = (ev: KeyboardEvent<HTMLTextAreaElement>) => {
    if (ev.key === "Enter" && !ev.shiftKey && !ev.nativeEvent.isComposing) {
      ev.preventDefault();
      void submit();
    }
  };

  const onPaste = (ev: ClipboardEvent<HTMLTextAreaElement>) => {
    const imgs = Array.from(ev.clipboardData.files).filter((f) => f.type.startsWith("image/"));
    if (imgs.length > 0) {
      ev.preventDefault();
      void uploadFiles(imgs);
    }
  };

  const onDrop = (ev: DragEvent<HTMLDivElement>) => {
    const imgs = Array.from(ev.dataTransfer.files).filter((f) => f.type.startsWith("image/"));
    if (imgs.length > 0) {
      ev.preventDefault();
      void uploadFiles(imgs);
    }
  };

  const switchHarness = (h: HarnessDescriptor) => {
    const efforts = h.efforts ?? [];
    const defaultModel = h.models[0]?.id ?? "";
    const defaultEffort = efforts.includes("medium") ? "medium" : (efforts[0] ?? "");
    onChangeSelection({ ...selection, agentKind: h.id, model: defaultModel, effort: defaultEffort });
  };

  const activeModelLabel =
    selectedHarness?.models.find((m) => m.id === selection.model)?.label || selection.model || selectedHarness?.models[0]?.label || "默认模型";

  return (
    <div className={`herdr-composer-wrap is-${mode}`} onDragOver={(e) => e.preventDefault()} onDrop={onDrop}>
      {mode === "hero" && (
        <div className="herdr-hero-header">
          <p className="herdr-hero-greeting">{timeGreeting()}</p>
          <h1 className="herdr-hero-headline">指派下一件事</h1>

          <div className="herdr-where-bar" aria-label="目标机器与目录">
            <select
              className="herdr-where-select"
              aria-label="选择机器"
              value={selectedMachine?.id ?? "local"}
              onChange={(e) => {
                const nextM = machines.find((m) => m.id === e.target.value);
                const firstProj = nextM?.projects[0];
                onChangeSelection({
                  ...selection,
                  machineId: e.target.value,
                  workspaceId: firstProj?.workspace_id ?? "",
                  cwd: firstProj?.cwd ?? "",
                });
              }}
            >
              {machines.map((m) => (
                <option key={m.id} value={m.id}>
                  {m.label}{m.online ? "" : "（离线）"}
                </option>
              ))}
            </select>
            <span className="herdr-where-sep" aria-hidden="true">›</span>
            <select
              className="herdr-where-select"
              aria-label="选择项目"
              value={selectedProject?.workspace_id ?? ""}
              onChange={(e) => {
                if (e.target.value === "__new__" && selectedMachine) {
                  onOpenProjectPicker(selectedMachine);
                  return;
                }
                const proj = selectedMachine?.projects.find((p) => p.workspace_id === e.target.value);
                onChangeSelection({ ...selection, workspaceId: proj?.workspace_id ?? "", cwd: proj?.cwd ?? "" });
              }}
            >
              {(selectedMachine?.projects ?? []).map((p) => (
                <option key={p.workspace_id} value={p.workspace_id}>
                  {p.label}{p.branch ? ` (${p.branch})` : ""}
                </option>
              ))}
              {(!selectedMachine || selectedMachine.projects.length === 0) && <option value="">默认目录</option>}
              <option value="__new__">+ 浏览或新建目录…</option>
            </select>
            <span className="herdr-where-sep" aria-hidden="true">›</span>
            {worktreeOpen ? (
              <input
                className="herdr-where-input"
                value={selection.worktreeBranch}
                onChange={(e) => onChangeSelection({ ...selection, worktreeBranch: e.target.value })}
                placeholder="新 worktree 分支名"
                onBlur={() => {
                  if (!selection.worktreeBranch.trim()) setWorktreeOpen(false);
                }}
                autoFocus
              />
            ) : (
              <button type="button" className="herdr-where-chip" onClick={() => setWorktreeOpen(true)}>
                {selection.worktreeBranch ? `worktree: ${selection.worktreeBranch}` : "原目录"}
              </button>
            )}
          </div>
        </div>
      )}

      <div className="herdr-capsule">
        {images.length > 0 && (
          <div className="herdr-attach-strip">
            {images.map((img, idx) => (
              <div key={`${img.path}-${idx}`} className="herdr-attach-chip">
                <img src={img.previewUrl} alt={img.name} />
                <button
                  type="button"
                  aria-label="移除图片"
                  onClick={() => setImages((prev) => prev.filter((_, i) => i !== idx))}
                >
                  ×
                </button>
              </div>
            ))}
          </div>
        )}

        <textarea
          className="herdr-textarea"
          rows={mode === "hero" ? 2 : 1}
          placeholder={mode === "hero" ? "说说想做什么…（可粘贴或拖入截图）" : "继续补充需求、追问或粘贴截图…"}
          value={text}
          onChange={(e) => setText(e.target.value)}
          onKeyDown={onKeyDown}
          onPaste={onPaste}
        />

        <div className="herdr-capsule-bar">
          <div className="herdr-capsule-left">
            <input
              ref={fileInputRef}
              type="file"
              accept="image/*"
              multiple
              hidden
              onChange={(e) => {
                if (e.target.files) void uploadFiles(e.target.files);
                e.target.value = "";
              }}
            />
            <button
              type="button"
              className="herdr-icon-btn"
              title="上传图片附件"
              aria-label="上传图片附件"
              disabled={uploading}
              onClick={() => fileInputRef.current?.click()}
            >
              <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" aria-hidden="true">
                <path d="m21.44 11.05-9.19 9.19a6 6 0 0 1-8.49-8.49l8.57-8.57A4 4 0 1 1 18 8.84l-8.59 8.57a2 2 0 0 1-2.83-2.83l8.49-8.48" strokeLinecap="round" strokeLinejoin="round" />
              </svg>
            </button>

            {mode === "hero" && (
              <button
                type="button"
                className="herdr-pill-btn"
                onClick={() =>
                  onChangeSelection({
                    ...selection,
                    permission: selection.permission === "ask" ? "auto" : "ask",
                  })
                }
                title="切换权限确认策略"
              >
                {selection.permission === "ask" ? "操作前确认" : "自动批准"}
              </button>
            )}

            {mode === "docked" && sessionStatus === "working" && onInterrupt && (
              <button type="button" className="herdr-pill-btn is-danger" onClick={onInterrupt}>
                中断 (Ctrl+C)
              </button>
            )}
          </div>

          <div className="herdr-capsule-right">
            {mode === "hero" && selectedHarness && (
              <div className="herdr-model-anchor" ref={menuRef}>
                <button
                  type="button"
                  className="herdr-model-trigger"
                  onClick={() => setHarnessMenuOpen((v) => !v)}
                  aria-expanded={harnessMenuOpen}
                >
                  <span>{selectedHarness.label}</span>
                  <span className="herdr-model-sep">·</span>
                  <span>{activeModelLabel}</span>
                  {selection.effort && <span className="herdr-model-effort">{selection.effort}</span>}
                  <span aria-hidden="true">▾</span>
                </button>

                {harnessMenuOpen && (
                  <div className="herdr-dual-popover" role="menu">
                    <div className="herdr-dual-left">
                      <span className="herdr-dual-title">Harness</span>
                      {harnesses.map((h) => (
                        <button
                          key={h.id}
                          type="button"
                          className={`herdr-dual-item${h.id === selectedHarness.id ? " is-active" : ""}`}
                          onClick={() => switchHarness(h)}
                        >
                          <strong>{h.label}</strong>
                          <span>{h.short}</span>
                        </button>
                      ))}
                    </div>
                    <div className="herdr-dual-right">
                      <span className="herdr-dual-title">模型</span>
                      {selectedHarness.models.map((m) => (
                        <button
                          key={m.id}
                          type="button"
                          className={`herdr-dual-item${selection.model === m.id ? " is-active" : ""}`}
                          onClick={() => {
                            onChangeSelection({ ...selection, model: m.id });
                            setHarnessMenuOpen(false);
                          }}
                        >
                          <strong>{m.label}</strong>
                          <span>{m.note}</span>
                        </button>
                      ))}
                      {(selectedHarness.efforts ?? []).length > 0 && (
                        <div className="herdr-effort-row">
                          <span className="herdr-dual-title">强度</span>
                          <div className="herdr-effort-chips">
                            {(selectedHarness.efforts ?? []).map((ef) => (
                              <button
                                key={ef}
                                type="button"
                                className={`herdr-effort-chip${selection.effort === ef ? " is-active" : ""}`}
                                onClick={() => onChangeSelection({ ...selection, effort: ef })}
                              >
                                {ef}
                              </button>
                            ))}
                          </div>
                        </div>
                      )}
                    </div>
                  </div>
                )}
              </div>
            )}

            <button
              type="button"
              className="herdr-send-btn"
              disabled={busy || uploading || (!text.trim() && images.length === 0)}
              onClick={() => void submit()}
              aria-label="发送"
            >
              <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" aria-hidden="true">
                <path d="M12 19V5" strokeLinecap="round" />
                <path d="m6 11 6-6 6 6" strokeLinecap="round" strokeLinejoin="round" />
              </svg>
            </button>
          </div>
        </div>
        {uploadErr && <p className="herdr-form-error herdr-capsule-err">{uploadErr}</p>}
      </div>
    </div>
  );
}

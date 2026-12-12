import type { HerdrApi } from "./api";
import type { HerdrMachineMeta, WorkspaceEntry, WorkspaceTreeResponse } from "./types";
import { useEffect, useMemo, useState } from "react";
import { basename, formatBytes } from "./workbench-file-utils";
import { WorkspaceFileView } from "./workbench-preview";

export function FilesTabIcon() {
  return (
    <svg viewBox="0 0 16 16" fill="none" data-icon="fill" aria-hidden="true">
      <path
        fillRule="evenodd"
        clipRule="evenodd"
        d="M5.559 2.141C6.065 2.141 6.558 2.302 6.967 2.599L7.818 3.219C8.047 3.385 8.324 3.475 8.607 3.475H11.967C13.287 3.475 14.358 4.546 14.358 5.867V11.467C14.358 12.787 13.287 13.858 11.967 13.858H4.033C2.712 13.858 1.641 12.787 1.641 11.467V4.533C1.642 3.212 2.712 2.142 4.033 2.141H5.559ZM2.692 7.859V11.467C2.692 12.207 3.292 12.808 4.033 12.808H11.967C12.708 12.808 13.308 12.208 13.308 11.467V7.859H2.692ZM4.033 3.192C3.292 3.192 2.692 3.792 2.692 4.533V6.808H13.308V5.867C13.308 5.126 12.708 4.525 11.967 4.525H8.607C8.102 4.525 7.609 4.365 7.2 4.068L6.348 3.448C6.119 3.281 5.843 3.192 5.559 3.192H4.033Z"
        fill="currentColor"
      />
    </svg>
  );
}

export function FileDocIcon({ name }: { name: string }) {
  const isImg = /\.(png|jpe?g|webp|gif|svg|bmp|ico|avif)$/i.test(name);
  if (isImg) {
    return (
      <svg className="herdr-wb-entry-icon is-image" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.75" aria-hidden="true">
        <rect x="3" y="4" width="18" height="16" rx="2" />
        <circle cx="8.5" cy="9.5" r="1.5" />
        <path d="m21 16-5-5-6 6-2-2-5 5" strokeLinecap="round" strokeLinejoin="round" />
      </svg>
    );
  }
  const isMd = /\.(md|mdx|markdown)$/i.test(name);
  const isCode = /\.(tsx?|jsx?|mjs|cjs|py|go|rs|java|c|cpp|h|hpp|css|scss|html?|json|toml|ya?ml|sh|sql)$/i.test(name);
  const toneClass = isMd ? " is-md" : isCode ? " is-code" : " is-plain";
  return (
    <svg className={`herdr-wb-entry-icon${toneClass}`} viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.75" aria-hidden="true">
      <path d="M14 2H7a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V7z" strokeLinejoin="round" />
      <path d="M14 2v5h5" strokeLinejoin="round" />
    </svg>
  );
}

function FolderRowIcon() {
  return (
    <svg className="herdr-wb-entry-icon is-folder" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.75" aria-hidden="true">
      <path d="M3 7.5A2.5 2.5 0 0 1 5.5 5H10l2 2h6.5A2.5 2.5 0 0 1 21 9.5v8a2.5 2.5 0 0 1-2.5 2.5h-13A2.5 2.5 0 0 1 3 17.5Z" strokeLinejoin="round" />
    </svg>
  );
}

/** 文件浏览标签：支持本机与 SSH 远端目录树懒加载、搜索过滤、宽屏双栏预览与窄屏下钻。 */
export function FilesTabPanel({
  api,
  machine,
  cwd,
  wide,
  visualsEnabled,
  designEnabled,
  onPublishToDesign,
  initialFile,
  onClearInitialFile,
  onPinFileTab,
  onOpenImage,
  onSendRef,
}: {
  api: HerdrApi;
  machine: HerdrMachineMeta;
  cwd: string;
  wide: boolean;
  visualsEnabled?: boolean;
  designEnabled?: boolean;
  onPublishToDesign?: (relPath: string, title?: string) => Promise<void>;
  initialFile?: string | null;
  onClearInitialFile?: () => void;
  onPinFileTab: (path: string) => void;
  onOpenImage: (url: string, revokeOnClose?: boolean) => void;
  onSendRef?: (refText: string) => void;
}) {
  const [curDir, setCurDir] = useState("");
  const [tree, setTree] = useState<WorkspaceTreeResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const [showHidden, setShowHidden] = useState(false);
  const [filterOpen, setFilterOpen] = useState(false);
  const [filter, setFilter] = useState("");
  const [selectedFile, setSelectedFile] = useState<string | null>(null);
  const [refreshTick, setRefreshTick] = useState(0);

  useEffect(() => {
    setCurDir("");
    setSelectedFile(null);
    setFilter("");
    setFilterOpen(false);
  }, [machine.id, cwd]);

  useEffect(() => {
    if (!initialFile) return;
    setSelectedFile(initialFile);
    const slash = initialFile.lastIndexOf("/");
    setCurDir(slash > 0 ? initialFile.slice(0, slash) : "");
    onClearInitialFile?.();
  }, [initialFile, onClearInitialFile]);

  useEffect(() => {
    if (!cwd || !machine.online) {
      setTree(null);
      return;
    }
    let alive = true;
    setLoading(true);
    setError("");
    void api
      .workspaceTree(machine.id, cwd, curDir, showHidden)
      .then((res) => {
        if (alive) setTree(res);
      })
      .catch((err) => {
        if (alive) setError(err instanceof Error ? err.message : String(err));
      })
      .finally(() => {
        if (alive) setLoading(false);
      });
    return () => {
      alive = false;
    };
  }, [api, machine.id, machine.online, cwd, curDir, showHidden, refreshTick]);

  const crumbs = useMemo(() => {
    const parts = curDir ? curDir.split("/").filter(Boolean) : [];
    const list: { label: string; dir: string }[] = [{ label: basename(cwd) || "/", dir: "" }];
    let acc = "";
    for (const part of parts) {
      acc = acc ? `${acc}/${part}` : part;
      list.push({ label: part, dir: acc });
    }
    return list;
  }, [cwd, curDir]);

  const visibleEntries = useMemo(() => {
    const raw = tree?.entries ?? [];
    const q = filter.trim().toLowerCase();
    if (!q) return raw;
    return raw.filter((e) => e.name.toLowerCase().includes(q));
  }, [tree, filter]);

  if (!cwd) {
    return <p className="herdr-wb-state">当前会话未绑定工作目录，请先选择带项目目录的会话。</p>;
  }
  if (!machine.online) {
    return <p className="herdr-wb-state is-error">机器「{machine.label}」离线，无法读取远端文件。</p>;
  }

  // 窄面板下打开文件时整面切换为文件预览（带返回按钮）；宽面板 ≥640px 时左右双栏
  if (selectedFile && !wide) {
    return (
      <WorkspaceFileView
        api={api}
        machineId={machine.id}
        cwd={cwd}
        relPath={selectedFile}
        visualsEnabled={visualsEnabled}
        designEnabled={designEnabled}
        onPublishToDesign={onPublishToDesign}
        onBack={() => setSelectedFile(null)}
        onPinTab={onPinFileTab}
        onOpenImage={onOpenImage}
        onSendRef={onSendRef}
      />
    );
  }

  return (
    <div className={`herdr-wb-files-layout${wide && selectedFile ? " is-split" : ""}`}>
      <div className="herdr-wb-files-browser">
        <header className="herdr-wb-subbar herdr-wb-files-bar">
          <div className="herdr-wb-location" aria-label="当前路径">
            <span className="herdr-wb-machine-tag" title={machine.ssh_target || "local"}>
              {machine.transport === "ssh" ? `SSH · ${machine.label}` : machine.label}
            </span>
            <div className="herdr-wb-crumbs">
              {crumbs.map((c, idx) => (
                <span key={c.dir || "root"} className="herdr-wb-crumb-item">
                  {idx > 0 ? <span className="herdr-wb-crumb-sep">/</span> : null}
                  <button
                    type="button"
                    className={`herdr-wb-crumb-btn${idx === crumbs.length - 1 ? " is-current" : ""}`}
                    onClick={() => setCurDir(c.dir)}
                  >
                    {c.label}
                  </button>
                </span>
              ))}
            </div>
          </div>
          <div className="herdr-wb-subbar-right">
            {tree?.parent !== null && tree?.parent !== undefined ? (
              <button
                type="button"
                className="herdr-wb-icon-btn"
                title="返回上级目录"
                aria-label="返回上级目录"
                onClick={() => setCurDir(tree.parent ?? "")}
              >
                <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
                  <path d="M12 19V5M5 12l7-7 7 7" />
                </svg>
              </button>
            ) : null}
            <button
              type="button"
              className={`herdr-wb-icon-btn${filterOpen || filter ? " is-active" : ""}`}
              title="筛选当前目录"
              aria-label="筛选当前目录"
              aria-pressed={filterOpen || Boolean(filter)}
              onClick={() => {
                if (filterOpen && !filter) setFilterOpen(false);
                else setFilterOpen((v) => !v);
              }}
            >
              <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" aria-hidden="true">
                <circle cx="11" cy="11" r="7" />
                <path d="m20 20-3.5-3.5" />
              </svg>
            </button>
            <button
              type="button"
              className={`herdr-wb-icon-btn${showHidden ? " is-active" : ""}`}
              title={showHidden ? "隐藏点文件" : "显示隐藏文件"}
              aria-label="切换隐藏文件"
              aria-pressed={showHidden}
              onClick={() => setShowHidden((v) => !v)}
            >
              <span className="herdr-wb-dotfile-glyph">.*</span>
            </button>
            <button
              type="button"
              className="herdr-wb-icon-btn"
              title="刷新目录"
              aria-label="刷新目录"
              onClick={() => setRefreshTick((n) => n + 1)}
            >
              <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
                <path d="M21 12a9 9 0 1 1-2.6-6.4L21 8" />
                <path d="M21 3v5h-5" />
              </svg>
            </button>
          </div>
        </header>

        {filterOpen || filter ? (
          <div className="herdr-wb-filter-bar">
            <input
              type="search"
              autoFocus
              value={filter}
              placeholder="筛选当前目录文件名…"
              aria-label="筛选当前目录文件名"
              onChange={(ev) => setFilter(ev.target.value)}
              onKeyDown={(ev) => {
                if (ev.key === "Escape") {
                  if (filter) setFilter("");
                  else setFilterOpen(false);
                }
              }}
            />
          </div>
        ) : null}
        {tree?.truncated ? (
          <p className="herdr-wb-trunc-note">
            当前目录项较多，已展示前 {tree.entries.length} 项{tree.total ? `（共 ${tree.total} 项）` : ""}
          </p>
        ) : null}

        <div className="herdr-wb-entry-list" role="list">
          {loading && !tree ? (
            <p className="herdr-wb-state">正在读取目录…</p>
          ) : error ? (
            <p className="herdr-wb-state is-error">{error}</p>
          ) : visibleEntries.length === 0 ? (
            <p className="herdr-wb-state">{filter ? "没有匹配的文件" : "空目录"}</p>
          ) : (
            visibleEntries.map((entry: WorkspaceEntry) => {
              const active = entry.kind === "file" && selectedFile === entry.path;
              return (
                <button
                  key={entry.path}
                  type="button"
                  role="listitem"
                  className={`herdr-wb-entry-row${active ? " is-active" : ""}`}
                  title={entry.path}
                  onClick={() => {
                    if (entry.kind === "directory") {
                      setCurDir(entry.path);
                      setFilter("");
                    } else {
                      setSelectedFile(entry.path);
                    }
                  }}
                >
                  <span className="herdr-wb-entry-main">
                    {entry.kind === "directory" ? <FolderRowIcon /> : <FileDocIcon name={entry.name} />}
                    <span className="herdr-wb-entry-name">{entry.name}</span>
                  </span>
                  <span className="herdr-wb-entry-meta">
                    {entry.kind === "directory" ? (
                      <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
                        <path d="m9 18 6-6-6-6" />
                      </svg>
                    ) : (
                      formatBytes(entry.size)
                    )}
                  </span>
                </button>
              );
            })
          )}
        </div>
      </div>

      {wide && selectedFile ? (
        <div className="herdr-wb-files-preview">
          <WorkspaceFileView
            api={api}
            machineId={machine.id}
            cwd={cwd}
            relPath={selectedFile}
            visualsEnabled={visualsEnabled}
            designEnabled={designEnabled}
            onPublishToDesign={onPublishToDesign}
            onPinTab={onPinFileTab}
            onOpenImage={onOpenImage}
            onSendRef={onSendRef}
          />
        </div>
      ) : null}
    </div>
  );
}

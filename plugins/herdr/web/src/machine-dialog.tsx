/** 机器管理与单面板交互式目录/Worktree 浏览器：支持机器切换、最近目录、面包屑、Git 分支标示、行内建目录与 Worktree。 */
import { useEffect, useMemo, useState } from "react";
import type { HerdrApi } from "./api";
import type { DirListResponse, HerdrMachineMeta } from "./types";

export function MachineManagerDialog({
  api,
  machines,
  onClose,
  onChanged,
}: {
  api: HerdrApi;
  machines: readonly HerdrMachineMeta[];
  onClose: () => void;
  onChanged: () => void;
}) {
  const [id, setId] = useState("");
  const [label, setLabel] = useState("");
  const [sshTarget, setSshTarget] = useState("");
  const [session, setSession] = useState("default");
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState("");

  const submit = async () => {
    const cleanTarget = sshTarget.trim();
    const cleanId = (id.trim() || cleanTarget.replace(/[^a-zA-Z0-9_-]/g, "-")).toLowerCase();
    if (!cleanId || !cleanTarget) {
      setErr("请填写 SSH 目标（例如 hua-home 或 user@host）");
      return;
    }
    setBusy(true);
    setErr("");
    try {
      await api.upsertMachine({
        id: cleanId,
        label: label.trim() || cleanTarget,
        transport: "ssh",
        ssh_target: cleanTarget,
        session: session.trim() || "default",
      });
      setId("");
      setLabel("");
      setSshTarget("");
      onChanged();
    } catch (e) {
      setErr(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="herdr-modal-scrim" role="dialog" aria-modal="true" aria-label="管理机器" onClick={onClose}>
      <div className="herdr-modal" onClick={(e) => e.stopPropagation()}>
        <header className="herdr-modal-head">
          <h3>机器与 SSH 连接</h3>
          <button type="button" className="herdr-icon-btn" onClick={onClose} aria-label="关闭">×</button>
        </header>

        <ul className="herdr-machine-list">
          {machines.map((m) => (
            <li key={m.id} className="herdr-machine-row">
              <span className={`herdr-machine-dot${m.online ? " is-online" : ""}`} />
              <div className="herdr-machine-row-copy">
                <strong>{m.label}</strong>
                <span>{m.transport === "local" ? `本机 · ${m.session}` : `ssh ${m.ssh_target} · ${m.session}`}</span>
              </div>
              {m.id !== "local" && (
                <button
                  type="button"
                  className="herdr-text-btn is-danger"
                  onClick={async () => {
                    await api.removeMachine(m.id);
                    onChanged();
                  }}
                >
                  移除
                </button>
              )}
            </li>
          ))}
        </ul>

        <div className="herdr-modal-form">
          <label>
            <span>SSH 目标（支持 ~/.ssh/config 别名）</span>
            <input value={sshTarget} onChange={(e) => setSshTarget(e.target.value)} placeholder="hua-home" />
          </label>
          <div className="herdr-modal-grid">
            <label>
              <span>显示名称</span>
              <input value={label} onChange={(e) => setLabel(e.target.value)} placeholder="家里的工作站" />
            </label>
            <label>
              <span>Herdr 会话名</span>
              <input value={session} onChange={(e) => setSession(e.target.value)} placeholder="default" />
            </label>
          </div>
          {err && <p className="herdr-form-error">{err}</p>}
          <div className="herdr-modal-actions">
            <button type="button" className="herdr-btn-secondary" onClick={onClose}>完成</button>
            <button type="button" className="herdr-btn-primary" disabled={busy} onClick={submit}>
              {busy ? "连接中…" : "添加机器"}
            </button>
          </div>
        </div>
      </div>
    </div>
  );
}

export function NewProjectDialog({
  api,
  machine: initialMachine,
  machines,
  recentDirsByMachine,
  worktreePrefs,
  onClose,
  onCreated,
}: {
  api: HerdrApi;
  machine: HerdrMachineMeta;
  machines?: readonly HerdrMachineMeta[];
  recentDirsByMachine?: Record<string, readonly string[]>;
  worktreePrefs?: Record<string, { enabled?: boolean; branch?: string }>;
  onClose: () => void;
  onCreated: (selected?: { machineId: string; cwd: string; worktreeBranch: string }) => void;
}) {
  const [machineId, setMachineId] = useState(initialMachine.id);
  const machine = useMemo(
    () => (machines?.find((m) => m.id === machineId) ?? initialMachine),
    [machines, machineId, initialMachine],
  );
  const [listing, setListing] = useState<DirListResponse | null>(null);
  const [filter, setFilter] = useState("");
  const [label, setLabel] = useState("");
  const [newDirName, setNewDirName] = useState("");
  const [showMkdir, setShowMkdir] = useState(false);
  const [useWorktree, setUseWorktree] = useState(false);
  const [worktreeBranch, setWorktreeBranch] = useState("");
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState("");

  const recentDirs = recentDirsByMachine?.[machine.id] ?? [];

  const loadPath = async (targetPath: string) => {
    setBusy(true);
    setErr("");
    setFilter("");
    try {
      const res = await api.listDirs(machine.id, targetPath);
      setListing(res);
      const savedPref = worktreePrefs?.[`${machine.id}:${res.path}`];
      if (savedPref) {
        setUseWorktree(Boolean(savedPref.enabled));
        setWorktreeBranch(savedPref.branch || "");
      } else {
        setUseWorktree(false);
        setWorktreeBranch("");
      }
    } catch (e) {
      setErr(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  };

  useEffect(() => {
    void loadPath("");
  }, [machine.id]);

  const breadcrumbs = useMemo(() => {
    if (!listing?.path) return [];
    const parts = listing.path.split("/").filter(Boolean);
    const crumbs: { name: string; path: string }[] = [{ name: "/", path: "/" }];
    let acc = "";
    for (const part of parts) {
      acc += `/${part}`;
      crumbs.push({ name: part, path: acc });
    }
    return crumbs.length > 5 ? [crumbs[0], { name: "…", path: "" }, ...crumbs.slice(-3)] : crumbs;
  }, [listing?.path]);

  const entries = useMemo(() => {
    const raw = listing?.entries?.length
      ? listing.entries
      : (listing?.dirs ?? []).map((name) => ({ name, is_git_repo: false, git_branch: "" }));
    const q = filter.trim().toLowerCase();
    return q ? raw.filter((e) => e.name.toLowerCase().includes(q)) : raw;
  }, [listing, filter]);

  const handleMkdir = async () => {
    if (!listing || !newDirName.trim()) return;
    setBusy(true);
    setErr("");
    try {
      const res = await api.mkdir(machine.id, listing.path, newDirName.trim());
      setNewDirName("");
      setShowMkdir(false);
      await loadPath(res.path);
    } catch (e) {
      setErr(e instanceof Error ? e.message : String(e));
      setBusy(false);
    }
  };

  const handleCreate = async () => {
    if (!listing) return;
    setBusy(true);
    setErr("");
    try {
      await api.createProject(machine.id, listing.path, label.trim());
      onCreated({
        machineId: machine.id,
        cwd: listing.path,
        worktreeBranch: useWorktree ? worktreeBranch.trim() : "",
      });
      onClose();
    } catch (e) {
      setErr(e instanceof Error ? e.message : String(e));
      setBusy(false);
    }
  };

  return (
    <div className="herdr-modal-scrim" role="dialog" aria-modal="true" aria-label="浏览目录与工作区" onClick={onClose}>
      <div className="herdr-modal herdr-modal--wide" onClick={(e) => e.stopPropagation()}>
        <header className="herdr-modal-head">
          <h3>选择项目目录 · {machine.label}</h3>
          <button type="button" className="herdr-icon-btn" onClick={onClose} aria-label="关闭">×</button>
        </header>

        {machines && machines.length > 1 ? (
          <div className="herdr-pop-chips herdr-dir-machines" role="tablist" aria-label="切换机器">
            {machines.map((m) => (
              <button
                key={m.id}
                type="button"
                role="tab"
                aria-selected={m.id === machine.id}
                className={`herdr-pop-chip${m.id === machine.id ? " is-active" : ""}`}
                onClick={() => setMachineId(m.id)}
              >
                {m.label}
              </button>
            ))}
          </div>
        ) : null}

        {recentDirs.length > 0 ? (
          <div className="herdr-dir-recents">
            <span className="herdr-dir-recents__label">最近目录</span>
            <div className="herdr-dir-recents__chips">
              {recentDirs.slice(0, 5).map((dir) => {
                const short = dir.split("/").filter(Boolean).at(-1) || dir;
                return (
                  <button
                    key={dir}
                    type="button"
                    className={`herdr-dir-recent-chip${listing?.path === dir ? " is-active" : ""}`}
                    title={dir}
                    onClick={() => void loadPath(dir)}
                  >
                    {short}
                  </button>
                );
              })}
            </div>
          </div>
        ) : null}

        <div className="herdr-dir-bar">
          <button
            type="button"
            className="herdr-btn-secondary"
            disabled={!listing || listing.parent === listing.path || busy}
            onClick={() => listing && void loadPath(listing.parent)}
          >
            上级
          </button>
          <nav className="herdr-dir-crumbs" aria-label="当前路径">
            {breadcrumbs.map((c, idx) => (
              <span key={`${c.path}-${idx}`} className="herdr-dir-crumb-wrap">
                {idx > 0 ? <span className="herdr-dir-crumb-sep">/</span> : null}
                {c.path ? (
                  <button type="button" className="herdr-dir-crumb" onClick={() => void loadPath(c.path)}>
                    {c.name}
                  </button>
                ) : (
                  <span className="herdr-dir-crumb-ellipsis">…</span>
                )}
              </span>
            ))}
          </nav>
          {listing?.is_git_repo ? (
            <span className="herdr-git-tag" title="当前目录为 Git 仓库">
              git{listing.git_branch ? ` · ${listing.git_branch}` : ""}
            </span>
          ) : null}
        </div>

        <div className="herdr-dir-filter-row">
          <input
            type="search"
            value={filter}
            onChange={(e) => setFilter(e.target.value)}
            placeholder="过滤当前目录下的子文件夹…"
            aria-label="过滤子文件夹"
          />
          <button
            type="button"
            className="herdr-btn-secondary"
            onClick={() => setShowMkdir((v) => !v)}
          >
            {showMkdir ? "收起新建" : "+ 新建目录"}
          </button>
        </div>

        {showMkdir ? (
          <div className="herdr-mkdir-row">
            <input
              autoFocus
              value={newDirName}
              onChange={(e) => setNewDirName(e.target.value)}
              placeholder="输入新目录名后回车…"
              onKeyDown={(e) => {
                if (e.key === "Enter" && newDirName.trim()) void handleMkdir();
              }}
            />
            <button type="button" className="herdr-btn-primary" disabled={busy || !newDirName.trim()} onClick={handleMkdir}>
              创建并进入
            </button>
          </div>
        ) : null}

        <div className="herdr-dir-list">
          {entries.map((entry) => (
            <button
              key={entry.name}
              type="button"
              className="herdr-dir-item"
              onClick={() => listing && void loadPath(`${listing.path.replace(/\/$/, "")}/${entry.name}`)}
            >
              <span className="herdr-dir-item-main">
                <span>{entry.name}</span>
                {entry.is_git_repo ? (
                  <span className="herdr-git-tag is-subtle">
                    git{entry.git_branch ? ` · ${entry.git_branch}` : ""}
                  </span>
                ) : null}
              </span>
              <span className="herdr-dir-arrow">›</span>
            </button>
          ))}
          {listing && entries.length === 0 && (
            <p className="herdr-empty-note">{filter ? "没有匹配的子文件夹" : "当前目录下没有子文件夹"}</p>
          )}
        </div>

        {listing?.is_git_repo ? (
          <div className="herdr-wt-box">
            <label className="herdr-wt-toggle">
              <input
                type="checkbox"
                checked={useWorktree}
                onChange={(e) => setUseWorktree(e.target.checked)}
              />
              <span>在独立 Git Worktree 分支中隔离工作</span>
            </label>
            {useWorktree ? (
              <input
                className="herdr-wt-input"
                value={worktreeBranch}
                onChange={(e) => setWorktreeBranch(e.target.value)}
                placeholder="分支名（例如 feat/herdr-demo，留空自动命名）"
              />
            ) : null}
          </div>
        ) : null}

        <label className="herdr-inline-field">
          <span>项目别名（可选）</span>
          <input value={label} onChange={(e) => setLabel(e.target.value)} placeholder="留空则使用目录名" />
        </label>

        {err && <p className="herdr-form-error">{err}</p>}
        <div className="herdr-modal-actions">
          <button type="button" className="herdr-btn-secondary" onClick={onClose}>取消</button>
          <button type="button" className="herdr-btn-primary" disabled={!listing || busy} onClick={handleCreate}>
            {busy ? "创建中…" : "以此目录建项目"}
          </button>
        </div>
      </div>
    </div>
  );
}

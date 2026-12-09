/** 机器管理与目录新建弹窗：统一纸墨轻弹层，支持增删 SSH 远端机与浏览/新建远端目录。 */
import { useEffect, useState } from "react";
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
  machine,
  onClose,
  onCreated,
}: {
  api: HerdrApi;
  machine: HerdrMachineMeta;
  onClose: () => void;
  onCreated: () => void;
}) {
  const [listing, setListing] = useState<DirListResponse | null>(null);
  const [label, setLabel] = useState("");
  const [newDirName, setNewDirName] = useState("");
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState("");

  const loadPath = async (targetPath: string) => {
    setBusy(true);
    setErr("");
    try {
      const res = await api.listDirs(machine.id, targetPath);
      setListing(res);
    } catch (e) {
      setErr(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  };

  useEffect(() => {
    void loadPath("");
  }, [machine.id]);

  const handleMkdir = async () => {
    if (!listing || !newDirName.trim()) return;
    setBusy(true);
    setErr("");
    try {
      const res = await api.mkdir(machine.id, listing.path, newDirName.trim());
      setNewDirName("");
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
      onCreated();
      onClose();
    } catch (e) {
      setErr(e instanceof Error ? e.message : String(e));
      setBusy(false);
    }
  };

  return (
    <div className="herdr-modal-scrim" role="dialog" aria-modal="true" aria-label="新建项目" onClick={onClose}>
      <div className="herdr-modal" onClick={(e) => e.stopPropagation()}>
        <header className="herdr-modal-head">
          <h3>在 {machine.label} 选择项目目录</h3>
          <button type="button" className="herdr-icon-btn" onClick={onClose} aria-label="关闭">×</button>
        </header>

        <div className="herdr-dir-bar">
          <button
            type="button"
            className="herdr-btn-secondary"
            disabled={!listing || listing.parent === listing.path || busy}
            onClick={() => listing && void loadPath(listing.parent)}
          >
            上一级
          </button>
          <code className="herdr-dir-path">{listing?.path ?? "加载中…"}</code>
        </div>

        <div className="herdr-dir-list">
          {(listing?.dirs ?? []).map((dir) => (
            <button
              key={dir}
              type="button"
              className="herdr-dir-item"
              onClick={() => listing && void loadPath(`${listing.path.replace(/\/$/, "")}/${dir}`)}
            >
              <span>{dir}</span>
              <span className="herdr-dir-arrow">›</span>
            </button>
          ))}
          {listing && listing.dirs.length === 0 && <p className="herdr-empty-note">当前目录下没有子文件夹</p>}
        </div>

        <div className="herdr-mkdir-row">
          <input
            value={newDirName}
            onChange={(e) => setNewDirName(e.target.value)}
            placeholder="新建子目录名…"
          />
          <button type="button" className="herdr-btn-secondary" disabled={busy || !newDirName.trim()} onClick={handleMkdir}>
            新建目录
          </button>
        </div>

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

import { useState } from "react";
import type { FleetSnapshot, HerdrMachineMeta, ModelCatalog } from "./types";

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

const problemLabels: Partial<Record<ModelCatalog["state"], string>> = {
  missing: "这台机器未安装此运行器", login_required: "请先登录这台机器上的运行器",
  unavailable: "读取可用模型失败", unsupported: "此运行器未暴露模型列表，使用它的默认模型",
};
export const catalogProblem = (catalog: ModelCatalog | null) => catalog ? (problemLabels[catalog.state] ?? "") : "正在读取目标机器的模型…";

export function HerdrTools({ fleet, catalog, selection, change, addProject, refresh }: {
  fleet: FleetSnapshot | null; catalog: ModelCatalog | null; selection: NewSessionSelection;
  change(next: NewSessionSelection): void; addProject(machine: HerdrMachineMeta): void; refresh(): void;
}) {
  const machine = fleet?.machines.find(({ id }) => id === selection.machineId);
  const harness = fleet?.harnesses.find(({ id }) => id === selection.agentKind);
  const selectedModel = catalog?.models.find(({ id }) => id === selection.model);
  const efforts = selectedModel?.efforts ?? harness?.efforts ?? [];
  return <details className="herdr-runtime-picker">
    <summary title="选择机器、运行器和模型"><span>{selectedModel?.label || harness?.label || "选择模型"}</span><span aria-hidden="true">⌄</span></summary>
    <div className="herdr-runtime-panel" aria-label="会话配置">
      <label>机器<select value={selection.machineId} onChange={({ target }) => {
        const next = fleet?.machines.find(({ id }) => id === target.value);
        const project = next?.projects[0];
        change({ ...selection, machineId: target.value, workspaceId: project?.workspace_id ?? "", cwd: project?.cwd ?? "", worktreeBranch: "", model: "", effort: "" });
      }}>{fleet?.machines.map(({ id, online, label }) => <option value={id} key={id}>{label}{online ? "" : "（离线）"}</option>)}</select></label>
      <label>项目<select value={selection.workspaceId} onChange={({ target }) => {
        if (target.value === "__new__" && machine) return addProject(machine);
        const project = machine?.projects.find(({ workspace_id }) => workspace_id === target.value);
        change({ ...selection, workspaceId: project?.workspace_id ?? "", cwd: project?.cwd ?? "", worktreeBranch: "" });
      }}><option value="">默认目录</option>{machine?.projects.map(({ workspace_id, label }) => <option key={workspace_id} value={workspace_id}>{label}</option>)}<option value="__new__">浏览或新建目录…</option></select></label>
      {selection.workspaceId ? <label>Worktree<input value={selection.worktreeBranch} placeholder="留空使用原目录" onChange={({ target }) => change({ ...selection, worktreeBranch: target.value })} /></label> : null}
      <label>运行器<select value={selection.agentKind} onChange={({ target }) => change({ ...selection, agentKind: target.value, model: "", effort: "" })}>{fleet?.harnesses.map(({ id, label }) => <option key={id} value={id}>{label}</option>)}</select></label>
      <label>模型<select value={selectedModel?.id ?? ""} disabled={catalog?.state !== "ready"} onChange={({ target }) => change({ ...selection, model: target.value, effort: "" })}>
        <option value="">运行器默认</option>{catalog?.models.map(({ id, label }) => <option key={id} value={id}>{label}</option>)}
      </select></label>
      {efforts.length ? <label>推理强度<select value={selection.effort} onChange={({ target }) => change({ ...selection, effort: target.value })}><option value="">默认</option>{efforts.map((effort) => <option key={effort}>{effort}</option>)}</select></label> : null}
      <label>权限<select value={selection.permission} onChange={({ target }) => change({ ...selection, permission: target.value === "auto" ? "auto" : "ask" })}><option value="ask">操作前确认</option><option value="auto">自动批准</option></select></label>
      <div className="herdr-runtime-refresh"><span role="status">{catalogProblem(catalog)}</span><button type="button" onClick={refresh}>刷新模型</button></div>
    </div>
  </details>;
}

export function HerdrPaneModel({ catalog, runner, model, disabled, refresh, apply }: {
  catalog: ModelCatalog | null; runner: string; model: string; disabled: boolean;
  refresh(): void; apply(model: string, effort: string): Promise<void>;
}) {
  const [choice, setChoice] = useState("");
  const [effort, setEffort] = useState("");
  const [error, setError] = useState("");
  const selected = catalog?.models.find(({ id }) => id === choice);
  if (runner !== "codex") return <span className="herdr-runtime-label" title="此运行器尚不支持在现有会话里换模型">{runner || "运行器"}</span>;
  const label = catalog?.models.find(({ id }) => id === model)?.label ?? (model || "Codex");
  return <details className="herdr-runtime-picker">
    <summary title="切换当前会话模型"><span>{label}</span><span aria-hidden="true">⌄</span></summary>
    <div className="herdr-runtime-panel" aria-label="当前会话模型">
      <label>模型<select value={selected?.id ?? ""} disabled={disabled || catalog?.state !== "ready"}
        onChange={({ target }) => { setChoice(target.value); setEffort(""); setError(""); }}>
        <option value="">选择模型</option>{catalog?.models.map(({ id, label }) => <option key={id} value={id}>{label}</option>)}
      </select></label>
      {selected?.efforts?.length ? <label>推理强度<select value={effort} disabled={disabled} onChange={({ target }) => setEffort(target.value)}>
        <option value="">运行器默认</option>{selected.efforts.map((item) => <option key={item} value={item}>{item}</option>)}
      </select></label> : null}
      <div className="herdr-runtime-refresh">
        <span role="status">{error || (disabled ? "会话空闲时可切换" : catalogProblem(catalog) || "仅当前会话生效")}</span>
        <button type="button" disabled={disabled} onClick={refresh}>刷新</button>
        <button type="button" disabled={disabled || !selected} onClick={(event) => {
          const panel = event.currentTarget.closest("details");
          if (!selected) return;
          setError("");
          void apply(selected.id, effort).then(() => { if (panel) panel.open = false; }).catch((issue: unknown) => setError(issue instanceof Error ? issue.message : String(issue)));
        }}>应用</button>
      </div>
    </div>
  </details>;
}

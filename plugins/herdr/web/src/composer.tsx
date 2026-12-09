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

export function HerdrTools({ fleet, catalog, selection, change, addProject, refresh, locked }: {
  fleet: FleetSnapshot | null; catalog: ModelCatalog | null; selection: NewSessionSelection;
  change(next: NewSessionSelection): void; addProject(machine: HerdrMachineMeta): void; refresh(): void; locked: boolean;
}) {
  const machine = fleet?.machines.find(({ id }) => id === selection.machineId);
  const harness = fleet?.harnesses.find(({ id }) => id === selection.agentKind);
  const selectedModel = catalog?.models.find(({ id }) => id === selection.model);
  const efforts = selectedModel?.efforts ?? harness?.efforts ?? [];
  if (locked) return <span className="herdr-runtime-label" title="此会话的模型由运行器启动参数决定">{harness?.label ?? selection.agentKind}{selection.model ? ` · ${selectedModel?.label ?? selection.model}` : ""}</span>;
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

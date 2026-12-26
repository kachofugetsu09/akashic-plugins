import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type CSSProperties, type ReactNode } from "react";
import { createPortal } from "react-dom";
import { useSpaceFactories } from "./factories";
import type { ChatModelRuntime } from "@akashic/models-ui-v1";
import type {
  CodexSpeed,
  FleetSnapshot,
  HarnessDescriptor,
  HerdrMachineMeta,
  ModelCatalog,
  PendingModelSwitch,
  PermissionModeOption,
  SessionSettings,
} from "./types";

export interface NewSessionSelection {
  machineId: string;
  workspaceId: string;
  cwd: string;
  worktreeBranch: string;
  agentKind: string;
  model: string;
  effort: string;
  speed: CodexSpeed | "";
  permission: string;
}

/** 模型、强度与加速能力都来自目标机器的目录。 */
export function selectMachine(selection: NewSessionSelection, machineId: string): NewSessionSelection {
  if (selection.machineId === machineId) return selection;
  return { ...selection, machineId, model: "", effort: "", speed: "" };
}

const RUNNER_LABELS: Record<string, string> = {
  codex: "Codex",
  agy: "Antigravity",
  claude: "Claude Code",
  opencode: "OpenCode",
};

const FALLBACK_PERMISSION_MODES: Record<string, readonly PermissionModeOption[]> = {
  codex: [
    { id: "on_request", label: "按需审批", desc: "模型按需请求人工确认（-a on-request）", flag: "-a on-request", tone: "default" },
    { id: "plan", label: "只读规划", desc: "只读沙箱，禁止写入与改写文件（-s read-only）", flag: "-s read-only", tone: "plan" },
    { id: "auto_review", label: "自动审查", desc: "工作区可写 + 自动审批审查（--approve-for-me）", flag: "--approve-for-me", tone: "default" },
    { id: "never", label: "工作区全自动", desc: "不弹窗确认，显式锁定工作区可写沙箱（-s workspace-write -a never）", flag: "-s workspace-write -a never", tone: "warn" },
    { id: "bypass", label: "跳过审批与沙箱", desc: "绕过审批与沙箱隔离，命令直接执行（高风险）", flag: "--dangerously-bypass-approvals-and-sandbox", tone: "danger" },
  ],
  agy: [
    { id: "default", label: "默认审批", desc: "Antigravity 默认模式，按配置审批编辑与命令", flag: "default", tone: "default" },
    { id: "accept_edits", label: "自动接受编辑", desc: "自动放行文件编辑，Shell 命令仍需确认（--mode accept-edits）", flag: "--mode accept-edits", tone: "default" },
    { id: "plan", label: "计划模式", desc: "只读调研与规划方案，不修改代码（--mode plan）", flag: "--mode plan", tone: "plan" },
    { id: "auto", label: "自动模式", desc: "启用 Antigravity Auto 模式（--mode auto）", flag: "--mode auto", tone: "warn" },
    { id: "bypass", label: "跳过全部确认", desc: "无条件放行所有工具审批（--dangerously-skip-permissions）", flag: "--dangerously-skip-permissions", tone: "danger" },
  ],
  claude: [
    { id: "default", label: "默认审批", desc: "修改文件与执行命令前确认（--permission-mode default）", flag: "--permission-mode default", tone: "default" },
    { id: "accept_edits", label: "自动接受编辑", desc: "自动放行文件编辑，命令仍需确认（--permission-mode acceptEdits）", flag: "--permission-mode acceptEdits", tone: "default" },
    { id: "plan", label: "计划模式", desc: "只读分析与规划（--permission-mode plan）", flag: "--permission-mode plan", tone: "plan" },
    { id: "dont_ask", label: "静默拒绝审批", desc: "自动拒绝原本需要审批的工具调用（--permission-mode dontAsk）", flag: "--permission-mode dontAsk", tone: "warn" },
    { id: "auto", label: "自动模式", desc: "由 Claude 分类器放行安全工具调用（--permission-mode auto）", flag: "--permission-mode auto", tone: "warn" },
    { id: "bypass", label: "跳过全部确认", desc: "绕过全部权限检查，直接执行工具与命令（高风险）", flag: "--dangerously-skip-permissions", tone: "danger" },
  ],
  opencode: [
    { id: "default", label: "默认策略", desc: "遵循 OpenCode 自身权限配置", flag: "default", tone: "default" },
  ],
};

export function permissionOptionsForRunner(
  runner: string,
  harness?: HarnessDescriptor,
): readonly PermissionModeOption[] {
  if (harness?.permission_modes?.length) return harness.permission_modes;
  const key = runner.trim().toLowerCase();
  return FALLBACK_PERMISSION_MODES[key] ?? FALLBACK_PERMISSION_MODES.agy;
}

export function resolvePermissionForRunner(
  runner: string,
  currentMode: string | undefined,
  harness?: HarnessDescriptor,
): string {
  const options = permissionOptionsForRunner(runner, harness);
  const raw = (currentMode || "").trim().toLowerCase();
  if (raw && options.some((opt) => opt.id === raw)) return raw;
  const key = runner.trim().toLowerCase();
  if (raw === "ask" || raw === "default" || raw === "on_request") {
    return harness?.default_permission || options[0]?.id || "default";
  }
  if (raw === "auto" && key === "codex") return "never";
  if (raw === "never" && key !== "codex" && options.some((o) => o.id === "auto")) return "auto";
  if (raw === "accept_edits" && key === "codex") return "auto_review";
  if (raw === "auto_review" && key !== "codex" && options.some((o) => o.id === "accept_edits")) return "accept_edits";
  return harness?.default_permission || options[0]?.id || "default";
}

export function permissionLabel(mode: string | undefined, runner = "agy", harness?: HarnessDescriptor): string {
  const options = permissionOptionsForRunner(runner, harness);
  const resolved = resolvePermissionForRunner(runner, mode, harness);
  const found = options.find((item) => item.id === resolved);
  return found ? found.label : options[0]?.label || "默认审批";
}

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

function svgDataUri(pathMarkup: string, extraAttrs = ""): string {
  const svg = `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="%233a352f" ${extraAttrs}>${pathMarkup}</svg>`;
  return `data:image/svg+xml;utf8,${encodeURIComponent(svg)}`;
}

const HARNESS_ICON_URLS: Record<string, string> = {
  claude: svgDataUri(
    '<path d="M4.709 15.955l4.72-2.647.08-.23-.08-.128H9.2l-.79-.048-2.698-.073-2.339-.097-2.266-.122-.571-.121L0 11.784l.055-.352.48-.321.686.06 1.52.103 2.278.158 1.652.097 2.449.255h.389l.055-.157-.134-.098-.103-.097-2.358-1.596-2.552-1.688-1.336-.972-.724-.491-.364-.462-.158-1.008.656-.722.881.06.225.061.893.686 1.908 1.476 2.491 1.833.365.304.145-.103.019-.073-.164-.274-1.355-2.446-1.446-2.49-.644-1.032-.17-.619a2.97 2.97 0 01-.104-.729L6.283.134 6.696 0l.996.134.42.364.62 1.414 1.002 2.229 1.555 3.03.456.898.243.832.091.255h.158V9.01l.128-1.706.237-2.095.23-2.695.08-.76.376-.91.747-.492.584.28.48.685-.067.444-.286 1.851-.559 2.903-.364 1.942h.212l.243-.242.985-1.306 1.652-2.064.73-.82.85-.904.547-.431h1.033l.76 1.129-.34 1.166-1.064 1.347-.881 1.142-1.264 1.7-.79 1.36.073.11.188-.02 2.856-.606 1.543-.28 1.841-.315.833.388.091.395-.328.807-1.969.486-2.309.462-3.439.813-.042.03.049.061 1.549.146.662.036h1.622l3.02.225.79.522.474.638-.079.485-1.215.62-1.64-.389-3.829-.91-1.312-.329h-.182v.11l1.093 1.068 2.006 1.81 2.509 2.33.127.578-.322.455-.34-.049-2.205-1.657-.851-.747-1.926-1.62h-.128v.17l.444.649 2.345 3.521.122 1.08-.17.353-.608.213-.668-.122-1.374-1.925-1.415-2.167-1.143-1.943-.14.08-.674 7.254-.316.37-.729.28-.607-.461-.322-.747.322-1.476.389-1.924.315-1.53.286-1.9.17-.632-.012-.042-.14.018-1.434 1.967-2.18 2.945-1.726 1.845-.414.164-.717-.37.067-.662.401-.589 2.388-3.036 1.44-1.882.93-1.086-.006-.158h-.055L4.132 18.56l-1.13.146-.487-.456.061-.746.231-.243 1.908-1.312-.006.006z"/>',
  ),
  codex: svgDataUri(
    '<path d="M9.064 3.344a4.578 4.578 0 012.285-.312c1 .115 1.891.54 2.673 1.275.01.01.024.017.037.021a.09.09 0 00.043 0 4.55 4.55 0 013.046.275l.047.022.116.057a4.581 4.581 0 012.188 2.399c.209.51.313 1.041.315 1.595a4.24 4.24 0 01-.134 1.223.123.123 0 00.03.115c.594.607.988 1.33 1.183 2.17.289 1.425-.007 2.71-.887 3.854l-.136.166a4.548 4.548 0 01-2.201 1.388.123.123 0 00-.081.076c-.191.551-.383 1.023-.74 1.494-.9 1.187-2.222 1.846-3.711 1.838-1.187-.006-2.239-.44-3.157-1.302a.107.107 0 00-.105-.024c-.388.125-.78.143-1.204.138a4.441 4.441 0 01-1.945-.466 4.544 4.544 0 01-1.61-1.335c-.152-.202-.303-.392-.414-.617a5.81 5.81 0 01-.37-.961 4.582 4.582 0 01-.014-2.298.124.124 0 00.006-.056.085.085 0 00-.027-.048 4.467 4.467 0 01-1.034-1.651 3.896 3.896 0 01-.251-1.192 5.189 5.189 0 01.141-1.6c.337-1.112.982-1.985 1.933-2.618.212-.141.413-.251.601-.33.215-.089.43-.164.646-.227a.098.098 0 00.065-.066 4.51 4.51 0 01.829-1.615 4.535 4.535 0 011.837-1.388zm3.482 10.565a.637.637 0 000 1.272h3.636a.637.637 0 100-1.272h-3.636zM8.462 9.23a.637.637 0 00-1.106.631l1.272 2.224-1.266 2.136a.636.636 0 101.095.649l1.454-2.455a.636.636 0 00.005-.64L8.462 9.23z"/>',
  ),
  agy: svgDataUri(
    '<path d="M21.751 22.607c1.34 1.005 3.35.335 1.508-1.508C17.73 15.74 18.904 1 12.037 1 5.17 1 6.342 15.74.815 21.1c-2.01 2.009.167 2.511 1.507 1.506 5.192-3.517 4.857-9.714 9.715-9.714 4.857 0 4.522 6.197 9.714 9.715z"/>',
    'fill-rule="evenodd"',
  ),
  opencode: svgDataUri('<path d="M16 6H8v12h8V6zm4 16H4V2h16v20z"/>', 'fill-rule="evenodd"'),
};

function defaultContextWindow(runner: string, modelId: string): number {
  const low = modelId.toLowerCase();
  if (low.includes("gemini") || low.includes("hydrogen")) return 1_000_000;
  if (low.includes("claude")) return 200_000;
  if (runner === "codex" || low.includes("gpt-") || low.includes("astra") || low.includes("luna")) return 256_000;
  return 128_000;
}

/** 将 Herdr ModelCatalog 映射为 Akashic 全装共享的 ChatModelRuntime[]，供原生 ModelCapsulePicker 渲染。 */
export function toChatRuntimes(
  runner: string,
  catalog: ModelCatalog | null,
  harness?: HarnessDescriptor,
  fallbackModelId?: string,
  fallbackLabel?: string,
): ChatModelRuntime[] {
  const key = runner.trim().toLowerCase();
  const sourceName = harness?.label || runnerDisplayName(key);
  const icon = HARNESS_ICON_URLS[key] ?? "";
  const list = catalog?.models ?? [];
  const runtimes: ChatModelRuntime[] = list.map((m) => {
    const efforts = m.efforts?.length
      ? [...m.efforts]
      : key === "codex"
        ? (harness?.efforts?.length ? [...harness.efforts] : ["low", "medium", "high", "xhigh"])
        : [];
    return {
      id: m.id,
      model: m.label || m.id,
      provider: key,
      sourceId: key,
      sourceName,
      icon,
      roles: ["chat"],
      contextWindow: m.context_window ?? defaultContextWindow(key, m.id),
      inputModalities: m.vision === false ? ["text"] : ["text", "image"],
      reasoningEffort: m.default_effort ?? (efforts.includes("medium") ? "medium" : efforts[0] ?? ""),
      supportedReasoningEfforts: efforts,
    };
  });
  if (fallbackModelId && !runtimes.some((r) => r.id.toLowerCase() === fallbackModelId.toLowerCase())) {
    const efforts = key === "codex" ? (harness?.efforts?.length ? [...harness.efforts] : ["low", "medium", "high", "xhigh"]) : [];
    runtimes.unshift({
      id: fallbackModelId,
      model: fallbackLabel || fallbackModelId,
      provider: key,
      sourceId: key,
      sourceName,
      icon,
      roles: ["chat"],
      contextWindow: defaultContextWindow(key, fallbackModelId),
      inputModalities: ["text", "image"],
      reasoningEffort: efforts.includes("medium") ? "medium" : efforts[0] ?? "",
      supportedReasoningEfforts: efforts,
    });
  }
  return runtimes;
}

/** 官方真实品牌单色矢量徽标（Claude 12瓣日芒 / Codex 云花终端 / Antigravity 拱弧 / OpenCode 框标），对齐 Alma 与 Akashic 纸墨视觉。 */
export function HarnessGlyph({ agent, className = "herdr-session-glyph" }: { agent?: string; className?: string }) {
  const kind = (agent || "").trim().toLowerCase();
  if (kind === "claude") {
    return (
      <svg className={className} width="14" height="14" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true">
        <path d="M4.709 15.955l4.72-2.647.08-.23-.08-.128H9.2l-.79-.048-2.698-.073-2.339-.097-2.266-.122-.571-.121L0 11.784l.055-.352.48-.321.686.06 1.52.103 2.278.158 1.652.097 2.449.255h.389l.055-.157-.134-.098-.103-.097-2.358-1.596-2.552-1.688-1.336-.972-.724-.491-.364-.462-.158-1.008.656-.722.881.06.225.061.893.686 1.908 1.476 2.491 1.833.365.304.145-.103.019-.073-.164-.274-1.355-2.446-1.446-2.49-.644-1.032-.17-.619a2.97 2.97 0 01-.104-.729L6.283.134 6.696 0l.996.134.42.364.62 1.414 1.002 2.229 1.555 3.03.456.898.243.832.091.255h.158V9.01l.128-1.706.237-2.095.23-2.695.08-.76.376-.91.747-.492.584.28.48.685-.067.444-.286 1.851-.559 2.903-.364 1.942h.212l.243-.242.985-1.306 1.652-2.064.73-.82.85-.904.547-.431h1.033l.76 1.129-.34 1.166-1.064 1.347-.881 1.142-1.264 1.7-.79 1.36.073.11.188-.02 2.856-.606 1.543-.28 1.841-.315.833.388.091.395-.328.807-1.969.486-2.309.462-3.439.813-.042.03.049.061 1.549.146.662.036h1.622l3.02.225.79.522.474.638-.079.485-1.215.62-1.64-.389-3.829-.91-1.312-.329h-.182v.11l1.093 1.068 2.006 1.81 2.509 2.33.127.578-.322.455-.34-.049-2.205-1.657-.851-.747-1.926-1.62h-.128v.17l.444.649 2.345 3.521.122 1.08-.17.353-.608.213-.668-.122-1.374-1.925-1.415-2.167-1.143-1.943-.14.08-.674 7.254-.316.37-.729.28-.607-.461-.322-.747.322-1.476.389-1.924.315-1.53.286-1.9.17-.632-.012-.042-.14.018-1.434 1.967-2.18 2.945-1.726 1.845-.414.164-.717-.37.067-.662.401-.589 2.388-3.036 1.44-1.882.93-1.086-.006-.158h-.055L4.132 18.56l-1.13.146-.487-.456.061-.746.231-.243 1.908-1.312-.006.006z" />
      </svg>
    );
  }
  if (kind === "codex") {
    return (
      <svg className={className} width="14" height="14" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true">
        <path d="M9.064 3.344a4.578 4.578 0 012.285-.312c1 .115 1.891.54 2.673 1.275.01.01.024.017.037.021a.09.09 0 00.043 0 4.55 4.55 0 013.046.275l.047.022.116.057a4.581 4.581 0 012.188 2.399c.209.51.313 1.041.315 1.595a4.24 4.24 0 01-.134 1.223.123.123 0 00.03.115c.594.607.988 1.33 1.183 2.17.289 1.425-.007 2.71-.887 3.854l-.136.166a4.548 4.548 0 01-2.201 1.388.123.123 0 00-.081.076c-.191.551-.383 1.023-.74 1.494-.9 1.187-2.222 1.846-3.711 1.838-1.187-.006-2.239-.44-3.157-1.302a.107.107 0 00-.105-.024c-.388.125-.78.143-1.204.138a4.441 4.441 0 01-1.945-.466 4.544 4.544 0 01-1.61-1.335c-.152-.202-.303-.392-.414-.617a5.81 5.81 0 01-.37-.961 4.582 4.582 0 01-.014-2.298.124.124 0 00.006-.056.085.085 0 00-.027-.048 4.467 4.467 0 01-1.034-1.651 3.896 3.896 0 01-.251-1.192 5.189 5.189 0 01.141-1.6c.337-1.112.982-1.985 1.933-2.618.212-.141.413-.251.601-.33.215-.089.43-.164.646-.227a.098.098 0 00.065-.066 4.51 4.51 0 01.829-1.615 4.535 4.535 0 011.837-1.388zm3.482 10.565a.637.637 0 000 1.272h3.636a.637.637 0 100-1.272h-3.636zM8.462 9.23a.637.637 0 00-1.106.631l1.272 2.224-1.266 2.136a.636.636 0 101.095.649l1.454-2.455a.636.636 0 00.005-.64L8.462 9.23z" />
      </svg>
    );
  }
  if (kind === "agy" || kind === "antigravity") {
    return (
      <svg className={className} width="14" height="14" viewBox="0 0 24 24" fill="currentColor" fillRule="evenodd" aria-hidden="true">
        <path d="M21.751 22.607c1.34 1.005 3.35.335 1.508-1.508C17.73 15.74 18.904 1 12.037 1 5.17 1 6.342 15.74.815 21.1c-2.01 2.009.167 2.511 1.507 1.506 5.192-3.517 4.857-9.714 9.715-9.714 4.857 0 4.522 6.197 9.714 9.715z" />
      </svg>
    );
  }
  if (kind === "opencode") {
    return (
      <svg className={className} width="14" height="14" viewBox="0 0 24 24" fill="currentColor" fillRule="evenodd" aria-hidden="true">
        <path d="M16 6H8v12h8V6zm4 16H4V2h16v20z" />
      </svg>
    );
  }
  return (
    <svg className={className} width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <polyline points="5 17 10 12 5 7" />
      <line x1="12" x2="19" y1="17" y2="17" />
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

function FolderGlyph() {
  return (
    <svg className="herdr-pill-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.75" aria-hidden="true">
      <path d="M3 7.5A2.5 2.5 0 0 1 5.5 5H10l2 2h6.5A2.5 2.5 0 0 1 21 9.5v8a2.5 2.5 0 0 1-2.5 2.5h-13A2.5 2.5 0 0 1 3 17.5Z" />
    </svg>
  );
}

function ShieldGlyph() {
  return (
    <svg className="herdr-pill-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.75" aria-hidden="true">
      <path d="M12 3 5 6v6c0 4.5 3 7.8 7 9 4-1.2 7-4.5 7-9V6l-7-3Z" strokeLinejoin="round" />
    </svg>
  );
}

/** 锚定在触发钮上方的 Paper & Ink 浮层：先量位再挂，0 跳变。 */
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

/** 按当前运行器动态展示真实权限模式胶囊（新建会话与运行中会话共用）。 */
function PermissionModePill({
  runner,
  harness,
  value,
  pendingValue,
  running,
  disabled,
  onSelect,
}: {
  runner: string;
  harness?: HarnessDescriptor;
  value?: string;
  pendingValue?: string | null;
  running?: boolean;
  disabled?: boolean;
  onSelect: (mode: string) => void;
}) {
  const [open, setOpen] = useState(false);
  const triggerRef = useRef<HTMLButtonElement>(null);
  const options = useMemo(() => permissionOptionsForRunner(runner, harness), [runner, harness]);
  const current = resolvePermissionForRunner(runner, pendingValue || value, harness);
  const currentOpt = options.find((item) => item.id === current) ?? options[0];
  const label = currentOpt?.label ?? "默认审批";
  const tone = currentOpt?.tone ?? "default";
  const runnerName = harness?.label || runnerDisplayName(runner);

  if (options.length <= 1) {
    return (
      <span
        className="herdr-composer-pill herdr-perm-pill is-static"
        title={`${runnerName}：${currentOpt?.desc || label}`}
      >
        <ShieldGlyph />
        <span className="herdr-pill-text">{label}</span>
      </span>
    );
  }

  return (
    <>
      <button
        ref={triggerRef}
        type="button"
        className={`herdr-composer-pill herdr-perm-pill${open ? " is-open" : ""}${tone === "warn" ? " is-warn" : ""}${tone === "danger" ? " is-danger" : ""}${tone === "plan" ? " is-plan" : ""}`}
        aria-haspopup="listbox"
        aria-expanded={open}
        aria-label={`${runnerName} 审批模式：${label}`}
        title={currentOpt?.flag ? `${runnerName} · ${label} (${currentOpt.flag})` : `${runnerName} · ${label}`}
        disabled={disabled}
        onClick={() => setOpen((v) => !v)}
      >
        <ShieldGlyph />
        <span className="herdr-pill-text">{label}</span>
      </button>
      <AnchoredPopover open={open} anchorRef={triggerRef} onClose={() => setOpen(false)} label={`${runnerName} 审批模式`} width={300}>
        <div className="herdr-pop-section-head herdr-pop-perm-head">
          <span>{runnerName} 执行与审批模式</span>
          {running ? <span className="herdr-pop-perm-hint">本轮结束后生效</span> : null}
        </div>
        <div className="herdr-pop-list" role="listbox" aria-label={`${runnerName} 审批模式`}>
          {options.map((opt) => {
            const active = opt.id === current;
            return (
              <button
                key={opt.id}
                type="button"
                role="option"
                aria-selected={active}
                className={`herdr-pop-row${active ? " is-selected" : ""}${opt.tone === "danger" ? " is-danger-row" : ""}`}
                onClick={() => {
                  onSelect(opt.id);
                  setOpen(false);
                }}
              >
                <span className="herdr-pop-row-copy">
                  <span className="herdr-pop-row-main">
                    {opt.label}
                    {opt.flag ? <code className="herdr-pop-flag">{opt.flag}</code> : null}
                  </span>
                  <span className="herdr-pop-row-sub">{opt.desc}</span>
                </span>
                {active ? <CheckMark /> : null}
              </button>
            );
          })}
        </div>
      </AnchoredPopover>
    </>
  );
}

const SPEED_LABELS = { "": "跟随配置", default: "标准", fast: "Fast", ultrafast: "UltraFast" };

function availableSpeeds(catalog: ModelCatalog | null, model: string) {
  if (catalog?.state !== "ready" || !model) return [];
  return catalog.models.find((item) => item.id === model)?.speeds ?? [];
}

/** 显式关闭加速与沿用 Codex 配置是两个不同的选项。 */
function SpeedPicker({
  catalog, model, value, onSelect, restart, disabled,
}: {
  catalog: ModelCatalog | null;
  model: string;
  value: CodexSpeed | "";
  restart?: boolean;
  disabled?: boolean;
  onSelect(speed: CodexSpeed | ""): void;
}) {
  const [open, setOpen] = useState(false);
  const [confirm, setConfirm] = useState<CodexSpeed | null>(null);
  const trigger = useRef<HTMLButtonElement>(null);
  const speeds = availableSpeeds(catalog, model);
  const options: (CodexSpeed | "")[] = restart ? ["default", ...speeds] : ["", "default", ...speeds];
  const hint = !model ? "选择模型后查看加速档" : speeds.length ? "加速会额外消耗额度" : "当前模型未提供加速档";
  const label = `Codex 速度：${SPEED_LABELS[value]}`;
  const close = () => {
    setConfirm(null);
    setOpen(false);
  };
  const finish = (speed: CodexSpeed | "") => {
    if (speed !== value) onSelect(speed);
    close();
    trigger.current?.focus({ preventScroll: true });
  };
  if (restart && options.length === 1 && value === "default") return null;
  return (
    <>
      <button
        ref={trigger}
        type="button"
        className={`herdr-composer-pill herdr-speed${open ? " is-open" : ""}`}
        aria-label={label}
        title={disabled ? `${label}，等待会话空闲后可切换` : label}
        disabled={disabled}
        aria-haspopup="dialog"
        aria-expanded={open}
        onClick={() => open ? close() : setOpen(true)}
      >
        <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeLinecap="round" strokeLinejoin="round" strokeWidth="1.75" aria-hidden="true">
          <path d="M13.5 2 4 14h7l-1 8 10-13h-7z" />
        </svg>
        <span>{value ? SPEED_LABELS[value] : "速度"}</span>
      </button>
      <AnchoredPopover open={open} anchorRef={trigger} onClose={close} label="Codex 速度" width={256}>
        <div className="herdr-pop-section-head herdr-pop-perm-head">
          <span>Codex 速度</span>
          <span className="herdr-pop-perm-hint">{confirm === "default" ? "仅当前会话" : hint}</span>
        </div>
        <div className="herdr-pop-list herdr-speeds">
          {confirm ? (
            <>
              <p className="herdr-speed-note">从 {SPEED_LABELS[value]} 切换到 {SPEED_LABELS[confirm]} 需要重启当前 Codex 进程，并续接原对话。</p>
              <div className="herdr-speed-actions">
                <button type="button" className="herdr-pop-row" autoFocus onClick={() => finish(value)}>取消</button>
                <button type="button" className="herdr-pop-row is-selected" onClick={() => finish(confirm)}>重启并续接</button>
              </div>
            </>
          ) : options.map((speed) => (
            <button
              key={speed}
              type="button"
              className={`herdr-pop-row${speed === value ? " is-selected" : ""}`}
              aria-pressed={speed === value}
              autoFocus={speed === value}
              onClick={() => {
                if (restart && speed && speed !== value) setConfirm(speed);
                else finish(speed);
              }}
            >
              {SPEED_LABELS[speed]}
              {speed === value ? <CheckMark /> : null}
            </button>
          ))}
        </div>
      </AnchoredPopover>
    </>
  );
}

/** 新建会话的项目、审批、运行器与模型选择。 */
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
  const { ModelCapsulePicker } = useSpaceFactories();
  const [scopeOpen, setScopeOpen] = useState(false);
  const [runnerOpen, setRunnerOpen] = useState(false);
  const scopeBtnRef = useRef<HTMLButtonElement>(null);
  const runnerBtnRef = useRef<HTMLButtonElement>(null);
  // 按运行器独立记忆各自选择的权限模式，切换运行器时不串写彼此策略
  const permByRunnerRef = useRef<Record<string, string>>({});

  const machines = fleet?.machines ?? [];
  const harnesses = fleet?.harnesses ?? [];
  const machine = machines.find(({ id }) => id === selection.machineId) ?? machines[0];
  const project = machine?.projects.find(({ workspace_id }) => workspace_id === selection.workspaceId);
  const harness = harnesses.find(({ id }) => id === selection.agentKind);

  const scopeText = useMemo(() => {
    const mLabel = machine?.label || "本机";
    const pLabel = project?.label || (selection.cwd ? selection.cwd.split("/").filter(Boolean).at(-1) : "默认目录");
    const wt = selection.worktreeBranch.trim();
    return wt ? `${mLabel} · ${pLabel} (${wt})` : `${mLabel} · ${pLabel}`;
  }, [machine, project, selection.cwd, selection.worktreeBranch]);

  const runtimes = useMemo(
    () => toChatRuntimes(selection.agentKind, catalog, harness),
    [selection.agentKind, catalog, harness],
  );

  return (
    <div className="herdr-composer-tools">
      <div className="herdr-chin-lead">
        <button
          ref={scopeBtnRef}
          type="button"
          className={`herdr-composer-pill herdr-scope-pill${scopeOpen ? " is-open" : ""}`}
          aria-haspopup="dialog"
          aria-expanded={scopeOpen}
          title="选择机器、项目目录与 Git Worktree"
          onClick={() => {
            setRunnerOpen(false);
            setScopeOpen((v) => !v);
          }}
        >
          <FolderGlyph />
          <span className="herdr-pill-text">{scopeText}</span>
        </button>

        <AnchoredPopover open={scopeOpen} anchorRef={scopeBtnRef} onClose={() => setScopeOpen(false)} label="选择机器与项目" width={340}>
        <div className="herdr-pop-section">
          <div className="herdr-pop-section-head">
            <span>机器</span>
            <button
              type="button"
              className="herdr-pop-link"
              onClick={() => {
                setScopeOpen(false);
                openMachines();
              }}
            >
              管理
            </button>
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
                      ...selectMachine(selection, m.id),
                      workspaceId: firstProj?.workspace_id ?? "",
                      cwd: firstProj?.cwd ?? "",
                      worktreeBranch: "",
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
              <button
                type="button"
                className="herdr-pop-link"
                onClick={() => {
                  setScopeOpen(false);
                  addProject(machine);
                }}
              >
                浏览目录 / Worktree…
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
                    <span className="herdr-pop-row-main">
                      {p.label}
                      {p.branch ? <span className="herdr-pop-branch">{p.branch}</span> : null}
                    </span>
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

        {selection.workspaceId ? (
          <div className="herdr-pop-section herdr-pop-options">
            <label className="herdr-pop-field">
              <span>Git Worktree 分支（可选）</span>
              <input
                type="text"
                value={selection.worktreeBranch}
                placeholder="留空直接使用原目录"
                onChange={(ev) => change({ ...selection, worktreeBranch: ev.target.value })}
              />
            </label>
          </div>
        ) : null}
      </AnchoredPopover>

        <span className="herdr-chin-sep" aria-hidden="true" />

        <PermissionModePill
          runner={selection.agentKind}
          harness={harness}
          value={selection.permission}
          onSelect={(permission) => {
            permByRunnerRef.current[selection.agentKind] = permission;
            change({ ...selection, permission });
          }}
        />
      </div>

      <div className="herdr-chin-trail">
        <button
          ref={runnerBtnRef}
          type="button"
          className={`herdr-composer-pill herdr-runner-pill${runnerOpen ? " is-open" : ""}`}
          aria-haspopup="listbox"
          aria-expanded={runnerOpen}
          aria-label={`切换运行器，当前 ${harness?.label || runnerDisplayName(selection.agentKind)}`}
          title="切换运行器"
          onClick={() => {
            setScopeOpen(false);
            setRunnerOpen((v) => !v);
          }}
        >
          <HarnessGlyph agent={selection.agentKind} className="herdr-pill-glyph" />
          <span className="herdr-pill-text">{harness?.label || runnerDisplayName(selection.agentKind)}</span>
        </button>

        <AnchoredPopover open={runnerOpen} anchorRef={runnerBtnRef} onClose={() => setRunnerOpen(false)} label="选择运行器" width={200}>
          <div className="herdr-pop-list" role="listbox" aria-label="运行器">
            {harnesses.map((h) => {
              const active = h.id === selection.agentKind;
              return (
                <button
                  key={h.id}
                  type="button"
                  role="option"
                  aria-selected={active}
                  className={`herdr-pop-row${active ? " is-selected" : ""}`}
                  onClick={() => {
                    permByRunnerRef.current[selection.agentKind] = selection.permission;
                    const remembered = permByRunnerRef.current[h.id];
                    const nextPermission = remembered
                      ? resolvePermissionForRunner(h.id, remembered, h)
                      : h.default_permission || permissionOptionsForRunner(h.id, h)[0]?.id || "default";
                    change({ ...selection, agentKind: h.id, model: "", effort: "", speed: "", permission: nextPermission });
                    setRunnerOpen(false);
                  }}
                >
                  <span className="herdr-pop-runner-entry">
                    <HarnessGlyph agent={h.id} className="herdr-rail-glyph" />
                    <span className="herdr-pop-row-main">{h.label}</span>
                  </span>
                  {active ? <CheckMark /> : null}
                </button>
              );
            })}
          </div>
        </AnchoredPopover>

        <span className="herdr-chin-sep" aria-hidden="true" />

        {runtimes.length > 0 ? (
          <ModelCapsulePicker
            defaultRuntime=""
            runtimes={runtimes}
            selectedRuntimeId={selection.model}
            selectedEffort={selection.effort}
            disabled={false}
            follow={{
              label: "跟随运行器默认",
              detail: `不传 --model，由 ${harness?.label || runnerDisplayName(selection.agentKind)} 自行决定`,
            }}
            footerAction={{ label: "刷新可用模型目录", onClick: refresh }}
            onChange={(model, effort) => {
              const supported = availableSpeeds(catalog, model);
              const speed = selection.speed;
              change({ ...selection, model, effort, speed: !speed || speed === "default" || supported.includes(speed) ? speed : "" });
            }}
          />
        ) : (
          <span className="herdr-composer-pill is-static" title={catalogProblem(catalog)}>
            <span className="herdr-pill-text">{catalog ? (catalog.state === "unsupported" ? "默认模型" : "模型未就绪") : "读取模型…"}</span>
          </span>
        )}
        {selection.agentKind === "codex" && (
          <SpeedPicker
            catalog={catalog}
            model={selection.model}
            value={selection.speed}
            onSelect={(speed) => change({ ...selection, speed })}
          />
        )}
      </div>
    </div>
  );
}

/** 已有会话工具行：完全复用全装 Akashic 的 ModelCapsulePicker + 思考强度 + 运行中排队切换 + 权限模式胶囊。 */
export function HerdrPaneModel({
  catalog,
  harness,
  runner,
  model,
  effort,
  speed,
  settings,
  permission,
  pendingModel,
  pendingPermission,
  running,
  online,
  switching,
  refresh,
  apply,
  canRestart,
  changeSpeed,
  onChangePermission,
  onCompact,
}: {
  catalog: ModelCatalog | null;
  harness?: HarnessDescriptor;
  runner: string;
  model: string;
  effort: string;
  speed?: CodexSpeed;
  settings?: SessionSettings;
  permission?: string;
  pendingModel?: PendingModelSwitch | null;
  pendingPermission?: string | null;
  running: boolean;
  online: boolean;
  switching: boolean;
  refresh(): void;
  apply(model: string, effort: string): Promise<void>;
  canRestart: boolean;
  changeSpeed?: (speed: CodexSpeed) => Promise<void>;
  onChangePermission?: (mode: string) => Promise<void>;
  onCompact?: () => Promise<void>;
}) {
  const { ModelCapsulePicker } = useSpaceFactories();
  const normalizedRunner = runner.trim().toLowerCase();
  const canSwitch = normalizedRunner === "codex" || normalizedRunner === "agy" || normalizedRunner === "claude";

  const activeModelId = pendingModel?.model || model || settings?.model || "";
  const activeEffort = pendingModel?.effort || effort || settings?.effort || "";
  const speedDisabled = !canRestart || !online || running || switching || Boolean(pendingModel || pendingPermission);

  const runtimes = useMemo(
    () => toChatRuntimes(normalizedRunner, catalog, harness, activeModelId, settings?.model_label),
    [normalizedRunner, catalog, harness, activeModelId, settings?.model_label],
  );

  const matchedRuntime = useMemo(() => {
    if (!runtimes.length) return undefined;
    if (activeModelId) {
      const byId = runtimes.find((r) => r.id.toLowerCase() === activeModelId.toLowerCase());
      if (byId) return byId;
    }
    if (settings?.model_label) {
      const target = settings.model_label.toLowerCase();
      return runtimes.find((r) => r.model.toLowerCase() === target);
    }
    return undefined;
  }, [runtimes, activeModelId, settings?.model_label]);

  const statusHint = pendingModel
    ? `已预约：本轮结束后将切换至 ${pendingModel.model}${pendingModel.effort ? ` (${pendingModel.effort})` : ""}`
    : running
      ? "运行中切换将在本轮回复结束后自动生效"
      : undefined;

  if (!canSwitch || !runtimes.length) {
    return (
      <div className="herdr-composer-tools">
        <div className="herdr-chin-lead">
          {onChangePermission ? (
            <PermissionModePill
              runner={normalizedRunner}
              harness={harness}
              value={permission || settings?.permission}
              pendingValue={pendingPermission}
              running={running}
              disabled={!online || switching}
              onSelect={(mode) => void onChangePermission(mode)}
            />
          ) : null}
        </div>
        <div className="herdr-chin-trail">
          <span className="herdr-composer-pill is-static" title="当前运行器">
            <HarnessGlyph agent={normalizedRunner} className="herdr-pill-glyph" />
            <span className="herdr-pill-text">{settings?.model_label || runnerDisplayName(normalizedRunner)}</span>
          </span>
        </div>
      </div>
    );
  }

  return (
    <div className="herdr-composer-tools">
      <div className="herdr-chin-lead">
        {onChangePermission ? (
          <PermissionModePill
            runner={normalizedRunner}
            harness={harness}
            value={permission || settings?.permission}
            pendingValue={pendingPermission}
            running={running}
            disabled={!online || switching}
            onSelect={(mode) => void onChangePermission(mode)}
          />
        ) : null}
      </div>

      <div className="herdr-chin-trail">
        <ModelCapsulePicker
          defaultRuntime={matchedRuntime?.id ?? ""}
          runtimes={runtimes}
          selectedRuntimeId={matchedRuntime?.id ?? ""}
          selectedEffort={activeEffort}
          disabled={switching || !online}
          follow={null}
          triggerPrefix={<HarnessGlyph agent={normalizedRunner} className="herdr-pill-glyph" />}
          statusHint={statusHint}
          footerAction={
            onCompact
              ? { label: "压缩上下文 (/compact)", hint: running ? "需等待空闲" : "释放窗口", onClick: () => void onCompact(), disabled: running || !online }
              : { label: "刷新可用模型", onClick: refresh }
          }
          onChange={(nextModel, nextEffort) => {
            const targetId = nextModel || matchedRuntime?.id || runtimes[0].id;
            void apply(targetId, nextEffort);
          }}
        />
        {normalizedRunner === "codex" && speed && changeSpeed && (
          <SpeedPicker
            key={`${activeModelId}/${speed}/${speedDisabled}`}
            catalog={catalog}
            model={activeModelId}
            value={speed}
            restart
            disabled={speedDisabled}
            onSelect={(next) => { if (next) void changeSpeed(next); }}
          />
        )}
      </div>
    </div>
  );
}

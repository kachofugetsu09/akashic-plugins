import type { ComponentType, ReactNode } from "react";

export interface ChatModelRuntime {
  id: string;
  provider: string;
  model: string;
  sourceId: string;
  sourceName: string;
  icon: string;
  reasoningEffort: string;
  supportedReasoningEfforts: string[];
  roles: string[];
  contextWindow: number;
  inputModalities: string[];
}

export interface ModelCapsulePickerProps {
  defaultRuntime: string;
  runtimes: ChatModelRuntime[];
  selectedRuntimeId: string;
  selectedEffort: string;
  disabled: boolean;
  onChange: (runtimeId: string, effort: string) => void;
  /** 省略时保持 Akashic 默认「跟随默认模型」首行；传 null 则隐藏跟随行。 */
  follow?: { label: string; detail: string } | null;
  /** 可选触发按钮前置图标（例如 Herdr 的运行器标识）。 */
  triggerPrefix?: ReactNode;
  /** 可选面板底部动作（例如 Compact context）。 */
  footerAction?: { label: string; hint?: string; onClick: () => void; disabled?: boolean };
  /** 面板中状态提示（例如正在排队切换模型）。 */
  statusHint?: string;
}

export interface ModelPickerBodyProps {
  runtimes: ChatModelRuntime[];
  selectedId: string;
  follow: { label: string; detail: string } | null;
  onChoose: (runtimeId: string) => void;
}

export interface ModelFactories {
  "model.capsule.v1": ComponentType<ModelCapsulePickerProps>;
  "model.picker.v1": ComponentType<ModelPickerBodyProps>;
}

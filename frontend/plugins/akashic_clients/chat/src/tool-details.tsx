import { trackCopy, usageSource } from "./usage-telemetry";
import { LoadToolResult } from "./tool-preview";
import { copyText } from "./copy-text";
import type { AgentBlock, ToolBlock } from "./chat-message";
import { type ReactNode, useEffect, useMemo, useState } from "react";
import { readToolData, toolDataText } from "@/message-rendering-policy";
import { ToolResultContent } from "./tool-result-view";
import { SentAttachments } from "./attachment-card";
import { IconSwap } from "./icon-swap";
import { Check, ChevronDown, Copy } from "lucide-react";
import { ToolStepIcon } from "./tool-icon";
import { FindRegionCount } from "./thread-find";

export function toolHasDetails(block: ToolBlock): boolean {
  const resultValue = block.output === undefined ? block.errorText : block.output;
  return toolHasParameters(block.input) || toolHasValue(resultValue) || Boolean(block.attachments?.length);
}

// 展开后的参数与结果：工具行与任务卡共用；收起时不计算参数与结果文字。
// 标题行写过的参数只在它够短、且省掉后参数区还在时省略：长值要有处看全文，唯一参数也要留住复制入口。
function omitRepeated(parameters: [string, string][], omit: string | undefined): [string, string][] {
  const repeated = parameters.find(([name]) => name === omit);
  if (!repeated || parameters.length < 2 || repeated[1].length > 80) return parameters;
  return parameters.filter(([name]) => name !== omit);
}

export function ToolDetailSurface({ block, open, onCopyDetail, className = "", omit, named = false }: {
  block: ToolBlock;
  open: boolean;
  onCopyDetail?: (text: string) => void;
  className?: string;
  /** 标题行已经完整写出的参数，展开后不再重复；复制仍给全部参数。 */
  omit?: string;
  /** 工具行显示的是动作短语时，在第一节小标题后补上工具原名。 */
  named?: boolean;
}) {
  const resultValue = block.output === undefined ? block.errorText : block.output;
  const hasResult = toolHasValue(resultValue) || Boolean(block.attachments?.length);
  const parameters = useMemo(() => open ? omitRepeated(toolParameters(block.input), omit) : [], [block.input, open, omit]);
  const errorMessage = useMemo(() => open && block.status === "output-error" ? toolErrorMessage(resultValue) : null, [block.status, open, resultValue]);
  const toolName = named ? block.name : undefined;
  const result = useMemo(() => open ? toolDataText(resultValue) : "", [open, resultValue]);
  const parameterCopyText = useMemo(() => open ? toolParameterCopyText(block.input) : "", [block.input, open]);
  const [copyFailed, setCopyFailed] = useState(false);
  const [copiedDetail, setCopiedDetail] = useState<{ section: "parameters" | "result"; text: string } | null>(null);
  useEffect(() => {
    if (copiedDetail === null) return;
    const timer = window.setTimeout(() => setCopiedDetail(null), 1600);
    return () => window.clearTimeout(timer);
  }, [copiedDetail]);
  const copy = (section: "parameters" | "result", text: string) => (event: React.MouseEvent) => {
    const source = usageSource(event.currentTarget);
    setCopyFailed(false);
    const done = () => setCopiedDetail({ section, text });
    if (onCopyDetail) { onCopyDetail(text); done(); }
    else void copyText(text).then(() => { trackCopy(source, "tool"); done(); }, () => setCopyFailed(true));
  };
  const error = block.status === "output-error";
  return (
    <div className={`tool-detail-surface${className ? ` ${className}` : ""}`}>
      {copyFailed ? <span role="alert">复制失败，请手动复制</span> : null}
      {parameters.length > 0 ? (
        <section
          className="tool-detail-section"
          data-copied-highlight={copiedDetail?.section === "parameters" && copiedDetail.text === parameterCopyText ? "true" : undefined}
          aria-label="工具参数"
        >
          <ToolDetailHeading label="参数" meta={toolName} onCopy={copy("parameters", parameterCopyText)}
            copied={copiedDetail?.section === "parameters" && copiedDetail.text === parameterCopyText} />
          <dl className="tool-parameter-list">
            {parameters.map(([name, value]) => (
              <div className="tool-parameter" key={name}>
                <dt>{name}</dt>
                <dd>{value}</dd>
              </div>
            ))}
          </dl>
        </section>
      ) : null}
      {open && hasResult ? (
        <section
          className={`tool-detail-section${error ? " is-error" : ""}`}
          data-copied-highlight={copiedDetail?.section === "result" && copiedDetail.text === result ? "true" : undefined}
          aria-label={error ? "工具错误" : "工具结果"}
        >
          <ToolDetailHeading label={error ? "错误" : "结果"} meta={parameters.length ? undefined : toolName}
            onCopy={block.preview ? undefined : copy("result", result)}
            copied={copiedDetail?.section === "result" && copiedDetail.text === result} />
          {block.preview ? <LoadToolResult preview={block.preview} />
            : errorMessage !== null ? <ToolResultContent value={errorMessage} error />
            : toolHasValue(resultValue) ? <ToolResultContent value={resultValue} error={error}
              tool={{ owner: block.owner, name: block.name, arguments: block.input }} /> : null}
          {block.attachments?.length ? <SentAttachments items={block.attachments} /> : null}
        </section>
      ) : null}
    </div>
  );
}

function ToolDetailHeading({
  label,
  meta,
  copied,
  onCopy,
}: {
  label: string;
  meta?: string;
  copied: boolean;
  onCopy?: (event: React.MouseEvent) => void;
}) {
  return (
    <div className="tool-detail-heading">
      <h4>{label}{meta ? <span className="tool-detail-meta"> · {meta}</span> : null}</h4>
      {onCopy ? (
        <button
          className={copied ? "tool-detail-copy copied" : "tool-detail-copy"}
          type="button"
          aria-label={copied ? `${label}已复制` : `复制工具${label}`}
          onClick={onCopy}
        >
          <IconSwap state={copied} a={<Copy size={14} aria-hidden="true" />} b={<Check size={14} aria-hidden="true" />} />
          <span aria-live="polite">{copied ? "已复制" : "复制"}</span>
        </button>
      ) : null}
    </div>
  );
}

export function ToolStepSummary({
  block,
  description,
  stateLabel,
  quietState = false,
  expandable,
  open,
  matches = 0,
}: {
  block: ToolBlock;
  description: ToolDescription;
  stateLabel: ReactNode;
  /** 只有耗时：悬停或展开时才出现，静止的过程行只留动作与对象。 */
  quietState?: boolean;
  expandable: boolean;
  open: boolean;
  matches?: number;
}) {
  return (
    <span className="tool-step-heading">
      <span className="tool-step-title">
        <ToolStepIcon block={block} className="tool-step-icon" size={14} />
        <span title={block.label ? block.name : undefined}>{block.label ?? block.name}</span>
      </span>
      <ToolDescriptionText description={description} />
      <span className={`tool-step-state${quietState ? " is-quiet" : ""}`}><FindRegionCount count={matches} />{stateLabel}</span>
      {expandable ? <ChevronDown className={`tool-step-chevron ${open ? "open" : ""}`} size={14} /> : null}
    </span>
  );
}

// 路径摘要放不下时先收目录、保住文件名："plugins/runtime_di…/profiling.py"，而不是把文件名截成"profilin…"。
// 路径保持一个文本节点（拆成多个 flex 子项时，选中复制会在目录与文件名之间插入换行）；
// 放不下时从左侧省略，离文件最近的目录与文件名留到最后。title 是工具参数里的原始路径。
function ToolDescriptionText({ description }: { description: ToolDescription }) {
  if (description.kind !== "path") return <span className="tool-step-description">{description.text}</span>;
  return (
    <span className="tool-step-description tool-step-description--path" title={description.full}>
      <bdi>{description.text}</bdi>
    </span>
  );
}

/** repeats：行里已经完整写出的参数名，展开后的参数表不再重复它。 */
type ToolDescription = ({ kind: "text"; text: string } | { kind: "path"; text: string; full: string }) & { repeats?: string };

// 工具行摘要：优先模型写的 description；没有时取调用目标（文件、网址、检索词、命令），
// 不展开也知道读了哪个文件、搜了什么——只有工具名的一行等于没说。
export function toolDescription(input: unknown): ToolDescription {
  if (typeof input !== "object" || input === null || Array.isArray(input)) {
    return { kind: "text", text: "" };
  }
  const args = input as Record<string, unknown>;
  const text = (name: string) => typeof args[name] === "string" ? (args[name] as string).trim() : "";
  if (text("description")) return { kind: "text", text: text("description") };
  // 路径行只写末三段，完整路径在悬停提示里；网址只去掉协议。两者都算已写出。
  if (text("path")) return { kind: "path", text: text("path").split(/[\\/]/u).filter(Boolean).slice(-3).join("/"), full: text("path"), repeats: "path" };
  if (text("url")) return { kind: "text", text: text("url").replace(/^https?:\/\//u, ""), repeats: "url" };
  for (const name of ["query", "label", "title"]) if (text(name)) return { kind: "text", text: text(name), repeats: name };
  // 任务与命令只取首行：多行时展开后仍要看全文。
  const multiline = (name: string) => text(name).includes("\n") ? undefined : name;
  if (text("task")) return { kind: "text", text: firstLine(text("task")), repeats: multiline("task") };
  return { kind: "text", text: text("command").split("\n")[0] ?? "", repeats: text("command") ? multiline("command") : undefined };
}

export function firstLine(text: string): string {
  for (let start = 0; start < text.length;) {
    const end = text.indexOf("\n", start);
    const line = text.slice(start, end < 0 ? text.length : end).trim();
    if (line) return line;
    if (end < 0) break;
    start = end + 1;
  }
  return "";
}

// 收起时查找要计数的文字：展开后会看到的参数与结果；整组收起时再加上每一步的摘要行。
export function toolDetailFindText(block: ToolBlock): string {
  const parameters = toolParameters(block.input).map(([name, value]) => `${name} ${value}`);
  return [...parameters, toolDataText(block.output === undefined ? block.errorText : block.output)].join("\n");
}

export function agentBlockFindText(block: AgentBlock): string {
  return block.kind === "tool"
    ? `${block.name} ${toolDescription(block.input).text}\n${toolDetailFindText(block)}` : block.content;
}

function toolParameters(input: unknown): [string, string][] {
  if (typeof input !== "object" || input === null || Array.isArray(input)) return [];
  return Object.entries(input as Record<string, unknown>)
    .filter(([name]) => name !== "description")
    .map(([name, value]) => [name, toolValue(value)]);
}

function toolParameterCopyText(input: unknown): string {
  if (typeof input !== "object" || input === null || Array.isArray(input)) return "";
  const parameters = Object.fromEntries(
    Object.entries(input as Record<string, unknown>).filter(([name]) => name !== "description"),
  );
  return JSON.stringify(parameters, null, 2);
}

function toolHasParameters(input: unknown): boolean {
  return typeof input === "object"
    && input !== null
    && !Array.isArray(input)
    && Object.keys(input).some((name) => name !== "description");
}

// 报错常包在 JSON 里（{"error": "..."}）：取出给人读的那句；取不到时返回 null，照原样显示。
function toolErrorMessage(value: unknown): string | null {
  const data = readToolData(value);
  if (typeof data === "string") return data;
  if (data === null || typeof data !== "object" || Array.isArray(data)) return null;
  const record = data as Record<string, unknown>;
  for (const key of ["error", "message", "detail"]) {
    const item = record[key];
    if (typeof item === "string" && item.trim()) return item;
    if (item !== null && typeof item === "object" && typeof (item as Record<string, unknown>).message === "string") {
      return (item as Record<string, string>).message;
    }
  }
  return null;
}

// 失败行尾的一句原因：报错的首个非空行，长度交给样式省略。
export function toolErrorHeadline(block: ToolBlock): string {
  const value = block.output === undefined ? block.errorText : block.output;
  const text = toolErrorMessage(value) ?? toolDataText(value);
  return text.split("\n").map((line) => line.trim()).find(Boolean)?.slice(0, 160) ?? "";
}

function toolHasValue(value: unknown): boolean {
  return value !== undefined;
}

function toolValue(value: unknown): string {
  if (value === undefined) return "";
  if (value === null) return "null";
  if (typeof value === "string") return value;
  if (typeof value === "number" || typeof value === "boolean") return String(value);
  return JSON.stringify(value, null, 2) ?? String(value);
}

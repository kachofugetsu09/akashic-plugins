/** Herdr 专属附件预览、风控审批卡片、改动文件聚合条与运行中模型切换横幅。 */
import { useEffect, useState } from "react";
import type { HerdrApi } from "./api";
import type { ChangedFilesSummary } from "./timeline";
import type { BlockedApproval, PendingModelSwitch } from "./types";

export function HerdrImage({
  api,
  machineId,
  path,
  onOpen,
}: {
  api: HerdrApi;
  machineId: string;
  path: string;
  onOpen: (url: string) => void;
}) {
  const [url, setUrl] = useState<string>("");
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    let alive = true;
    setFailed(false);
    api
      .loadImageUrl(machineId, path)
      .then((u) => {
        if (alive) setUrl(u);
      })
      .catch(() => {
        if (alive) setFailed(true);
      });
    return () => {
      alive = false;
    };
  }, [api, machineId, path]);
  if (failed) return <span className="herdr-img-placeholder">图片不可用</span>;
  if (!url) return <span className="herdr-img-placeholder">载入图片…</span>;
  return (
    <button type="button" className="herdr-msg-img-btn" onClick={() => onOpen(url)}>
      <img src={url} alt={path} />
    </button>
  );
}

/** 纸张风控审批卡片：2px 语义竖线、高危命令禁用“永久放行”、键盘快捷键 1-9/Esc、支持多选与自定义文本。 */
export function ApprovalCard({
  approval,
  busy,
  shortcutsEnabled = true,
  onAnswer,
}: {
  approval: BlockedApproval;
  busy: boolean;
  shortcutsEnabled?: boolean;
  onAnswer: (body: { option?: number; options?: number[]; text?: string; cancel?: boolean; expected_fingerprint?: string }) => Promise<void>;
}) {
  const [customText, setCustomText] = useState("");
  const [checkedSet, setCheckedSet] = useState<Set<number>>(
    () => new Set(approval.options.filter((o) => o.checked).map((o) => o.number)),
  );
  const isMulti = Boolean(approval.multi_select || approval.kind === "checkbox");
  const freeformOpt = approval.options.find(
    (o) => o.allows_text || /(?:other|type|custom|输入|说明|补充)/i.test(o.label),
  );
  const fp = approval.fingerprint;

  useEffect(() => {
    if (!shortcutsEnabled) return;
    const onKeyDown = (ev: KeyboardEvent) => {
      if (ev.defaultPrevented || busy) return;
      const target = ev.target as HTMLElement | null;
      if (target && (target.tagName === "INPUT" || target.tagName === "TEXTAREA" || target.isContentEditable)) {
        return;
      }
      if (ev.key === "Escape") {
        ev.preventDefault();
        void onAnswer({ cancel: true, expected_fingerprint: fp });
        return;
      }
      if (!isMulti && /^[1-9]$/.test(ev.key)) {
        const num = Number(ev.key);
        const opt = approval.options.find((o) => o.number === num);
        if (opt && !opt.blocked_by_danger) {
          ev.preventDefault();
          void onAnswer({ option: opt.number, expected_fingerprint: fp });
        }
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [approval.options, busy, fp, isMulti, onAnswer, shortcutsEnabled]);

  const toggleMulti = (num: number) => {
    setCheckedSet((prev) => {
      const next = new Set(prev);
      if (next.has(num)) next.delete(num);
      else next.add(num);
      return next;
    });
  };

  return (
    <section
      className={`herdr-approval-card${approval.dangerous ? " is-dangerous" : ""}`}
      aria-label="等待人工确认"
    >
      <div className="herdr-approval-head">
        <span className="herdr-approval-eyebrow">
          {approval.dangerous ? "高危操作风控确认" : isMulti ? "多选确认" : "需要确认"}
        </span>
        <span className="herdr-approval-keys" aria-hidden="true">
          {isMulti ? "勾选后提交 · Esc 取消" : "快捷键 1–9 · Esc 取消"}
        </span>
      </div>
      <h3 className="herdr-approval-question">{approval.question}</h3>
      {approval.dangerous && approval.danger_reason ? (
        <p className="herdr-approval-danger-note" role="alert">
          检测到高危命令（{approval.danger_reason}），已锁定「始终允许」选项，仅支持单次放行或拒绝。
        </p>
      ) : null}
      {approval.context && <pre className="herdr-approval-ctx">{approval.context}</pre>}
      <div className="herdr-approval-options">
        {approval.options.map((opt) => {
          const locked = Boolean(opt.blocked_by_danger);
          const isChecked = checkedSet.has(opt.number);
          return (
            <button
              key={opt.number}
              type="button"
              className={`herdr-approval-opt${!isMulti && opt.selected && !locked ? " is-default" : ""}${isMulti && isChecked ? " is-checked" : ""}${locked ? " is-locked" : ""}`}
              disabled={busy || locked}
              title={locked ? "高危命令禁止永久放行" : undefined}
              onClick={() => {
                if (isMulti) toggleMulti(opt.number);
                else void onAnswer({ option: opt.number, expected_fingerprint: fp });
              }}
            >
              <span className="herdr-approval-num">{isMulti ? (isChecked ? "✓" : "○") : opt.number}</span>
              <span>{opt.label}</span>
              {locked ? <span className="herdr-approval-lock">已锁定</span> : null}
            </button>
          );
        })}
      </div>
      <div className="herdr-approval-custom">
        {isMulti ? (
          <button
            type="button"
            className="herdr-btn-primary"
            disabled={busy || checkedSet.size === 0}
            onClick={() => void onAnswer({ options: [...checkedSet].sort((a, b) => a - b), expected_fingerprint: fp })}
          >
            确认所选 ({checkedSet.size})
          </button>
        ) : null}
        {freeformOpt && (
          <>
            <input
              value={customText}
              onChange={(e) => setCustomText(e.target.value)}
              placeholder={`输入“${freeformOpt.label}”说明后提交…`}
              onKeyDown={(e) => {
                if (e.key === "Enter" && customText.trim() && !busy) {
                  void onAnswer({ option: freeformOpt.number, text: customText.trim(), expected_fingerprint: fp });
                  setCustomText("");
                }
              }}
            />
            <button
              type="button"
              className="herdr-btn-secondary"
              disabled={busy || !customText.trim()}
              onClick={() => {
                void onAnswer({ option: freeformOpt.number, text: customText.trim(), expected_fingerprint: fp });
                setCustomText("");
              }}
            >
              提交文本
            </button>
          </>
        )}
        <button
          type="button"
          className="herdr-text-btn"
          disabled={busy}
          onClick={() => void onAnswer({ cancel: true, expected_fingerprint: fp })}
        >
          取消 (Esc)
        </button>
      </div>
    </section>
  );
}

/** 运行中预约模型切换提示条（挂载于 aboveComposer）。 */
export function PendingModelBanner({ pending }: { pending: PendingModelSwitch }) {
  return (
    <div className="herdr-pending-banner" role="status">
      <span className="herdr-pending-banner__dot" aria-hidden="true" />
      <span>
        已预约切换模型至 <strong>{pending.model}</strong>
        {pending.effort ? ` · ${pending.effort}` : ""}，本轮回复结束后自动生效
      </span>
    </div>
  );
}

/** 运行中预约权限模式切换提示条（挂载于 aboveComposer）。 */
export function PendingPermissionBanner({ label }: { label: string }) {
  return (
    <div className="herdr-pending-banner" role="status">
      <span className="herdr-pending-banner__dot" aria-hidden="true" />
      <span>
        已预约切换审批模式至 <strong>{label}</strong>，本轮回复结束后自动原位续接生效
      </span>
    </div>
  );
}

/** 对齐 Akashic workspace_changes 的克制尾注：默认仅一行 12px 轻下划线文字（无卡片无描边），点击就地展开文件与 Diff，并可一键在右侧工作台定位。 */
export function ChangedFilesBar({
  summary,
  onOpenInWorkbench,
}: {
  summary: ChangedFilesSummary;
  onOpenInWorkbench?: (path: string) => void;
}) {
  const [open, setOpen] = useState(false);
  const [expandedFile, setExpandedFile] = useState<string>("");
  if (!summary.files.length) return null;

  const statsPart = [
    summary.totalAdded > 0 ? `+${summary.totalAdded}` : "",
    summary.totalRemoved > 0 ? `−${summary.totalRemoved}` : "",
  ]
    .filter(Boolean)
    .join(" ");
  const triggerText = `改动了 ${summary.files.length} 个文件${statsPart ? ` ${statsPart}` : ""}`;

  return (
    <section className="herdr-changed-files" aria-label="本会话改动文件汇总">
      <button
        type="button"
        className="herdr-changed-files__link"
        aria-expanded={open}
        title={open ? "收起改动明细" : "查看改动明细"}
        onClick={() => {
          const next = !open;
          setOpen(next);
          if (next && summary.files.length === 1 && !expandedFile) {
            setExpandedFile(summary.files[0].path);
          }
        }}
      >
        {triggerText}
      </button>
      {open ? (
        <ul className="herdr-changed-files__list">
          {summary.files.map((f) => {
            const isExpanded = expandedFile === f.path;
            return (
              <li key={f.path} className="herdr-changed-files__item">
                <div className="herdr-changed-files__row-wrap">
                  <button
                    type="button"
                    className="herdr-changed-files__row"
                    aria-expanded={isExpanded}
                    onClick={() => setExpandedFile(isExpanded ? "" : f.path)}
                  >
                    <code className="herdr-changed-files__path">{f.path}</code>
                    <span className="herdr-changed-files__stats">
                      {f.added > 0 ? <em className="is-add">+{f.added}</em> : null}
                      {f.removed > 0 ? <em className="is-del">−{f.removed}</em> : null}
                    </span>
                  </button>
                  {onOpenInWorkbench ? (
                    <button
                      type="button"
                      className="herdr-changed-files__open"
                      title="在右侧工作台查看此文件改动"
                      onClick={() => onOpenInWorkbench(f.path)}
                    >
                      工作台
                    </button>
                  ) : null}
                </div>
                {isExpanded && f.diff ? (
                  <pre className="herdr-changed-files__diff">
                    {f.diff.split("\n").map((line, idx) => {
                      const cls = line.startsWith("+") && !line.startsWith("+++")
                        ? "is-add"
                        : line.startsWith("-") && !line.startsWith("---")
                          ? "is-del"
                          : line.startsWith("@@")
                            ? "is-hunk"
                            : "";
                      return (
                        <span key={idx} className={`herdr-diff-line ${cls}`}>
                          {line}
                          {"\n"}
                        </span>
                      );
                    })}
                  </pre>
                ) : null}
              </li>
            );
          })}
        </ul>
      ) : null}
    </section>
  );
}

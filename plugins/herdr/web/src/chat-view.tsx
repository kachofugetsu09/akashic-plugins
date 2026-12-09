/** Herdr-specific attachments and approval actions; ordinary messages render in the host. */
import { useEffect, useState } from "react";
import type { HerdrApi } from "./api";
import type { BlockedApproval } from "./types";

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

export function ApprovalCard({
  approval,
  busy,
  onAnswer,
}: {
  approval: BlockedApproval;
  busy: boolean;
  onAnswer: (body: { option?: number; text?: string; cancel?: boolean; expected_fingerprint?: string }) => Promise<void>;
}) {
  const [customText, setCustomText] = useState("");
  const freeformOpt = approval.options.find((o) => /(?:other|type|custom|输入|说明|补充)/i.test(o.label));
  const fp = approval.fingerprint;
  return (
    <section className="herdr-approval-card" aria-label="等待人工确认">
      <div className="herdr-approval-eyebrow">需要确认</div>
      <h3 className="herdr-approval-question">{approval.question}</h3>
      {approval.context && <pre className="herdr-approval-ctx">{approval.context}</pre>}
      <div className="herdr-approval-options">
        {approval.options.map((opt) => (
          <button
            key={opt.number}
            type="button"
            className={`herdr-approval-opt${opt.selected ? " is-default" : ""}`}
            disabled={busy}
            onClick={() => void onAnswer({ option: opt.number, expected_fingerprint: fp })}
          >
            <span className="herdr-approval-num">{opt.number}</span>
            <span>{opt.label}</span>
          </button>
        ))}
      </div>
      <div className="herdr-approval-custom">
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

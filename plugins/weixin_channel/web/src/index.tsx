import { useEffect, useRef, useState } from "react";
import type { WebHostContextV1 } from "@akashic/web-ui-v1";
import { Check, Field, registerForm, request } from "@akashic/plugin-kit/configuration";

interface QrStartResponse {
  session_id: string;
  qr_svg_data_url: string;
  message: string;
}

interface QrPollResponse {
  status: string;
  message: string;
  request_id?: string;
  saved?: boolean;
}

interface ConfigReceipt {
  state: string;
  error?: string;
}

function WeixinQrLoginBox({
  ctx,
  hasToken,
}: {
  ctx: WebHostContextV1;
  hasToken: boolean;
}) {
  const [qrSvg, setQrSvg] = useState("");
  const [sessionId, setSessionId] = useState("");
  const [status, setStatus] = useState("");
  const [message, setMessage] = useState("");
  const [error, setError] = useState("");
  const [verifyCode, setVerifyCode] = useState("");
  const [loading, setLoading] = useState(false);

  const genRef = useRef(0);
  const verifyCodeRef = useRef("");
  const timerRef = useRef<number | null>(null);
  const controllerRef = useRef<AbortController | null>(null);

  const stopActive = () => {
    genRef.current += 1;
    if (timerRef.current !== null) {
      window.clearTimeout(timerRef.current);
      timerRef.current = null;
    }
    if (controllerRef.current !== null) {
      controllerRef.current.abort();
      controllerRef.current = null;
    }
  };

  useEffect(() => {
    return () => {
      stopActive();
    };
  }, []);

  const waitReceipt = async (requestId: string, gen: number) => {
    const deadline = Date.now() + 20_000;
    while (genRef.current === gen && Date.now() < deadline) {
      const controller = new AbortController();
      controllerRef.current = controller;
      try {
        const receipt = await request<ConfigReceipt>(
          ctx,
          `/api/dashboard/weixin_channel/config/receipts/${encodeURIComponent(requestId)}`,
          { signal: controller.signal }
        );
        if (genRef.current !== gen) return;
        if (receipt.state === "active" || receipt.state === "superseded") {
          setMessage("微信扫码绑定已生效，正在刷新页面状态…");
          window.location.reload();
          return;
        }
        if (receipt.state === "failed") {
          setError(`配置应用失败：${receipt.error || "请检查设置后重试"}`);
          return;
        }
      } catch (err) {
        if (genRef.current !== gen) return;
        if (err instanceof DOMException && err.name === "AbortError") return;
        setError(err instanceof Error ? err.message : "查询配置生效状态失败");
        return;
      }
      await new Promise<void>((resolve) => {
        timerRef.current = window.setTimeout(resolve, 600);
      });
    }
    if (genRef.current === gen) {
      setMessage("凭据已提交，若页面状态尚未更新请手动刷新。");
    }
  };

  const pollOnce = async (sid: string, gen: number) => {
    if (genRef.current !== gen || !sid) return;
    if (timerRef.current !== null) {
      window.clearTimeout(timerRef.current);
      timerRef.current = null;
    }
    if (controllerRef.current !== null) {
      controllerRef.current.abort();
    }
    const controller = new AbortController();
    controllerRef.current = controller;
    try {
      const resp = await request<QrPollResponse>(ctx, "/api/dashboard/weixin_channel/qr/poll", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          session_id: sid,
          verify_code: verifyCodeRef.current,
        }),
        signal: controller.signal,
      });
      if (genRef.current !== gen) return;
      setStatus(resp.status);
      setMessage(resp.message);

      if (resp.status === "confirmed" || resp.status === "already_bound") {
        setQrSvg("");
        if (resp.saved && resp.request_id) {
          await waitReceipt(resp.request_id, gen);
        } else if (resp.saved) {
          setMessage("微信机器人已绑定并处于启用状态。");
          window.location.reload();
        }
        return;
      }
      if (resp.status === "expired" || resp.status === "verify_code_blocked" || resp.status === "error") {
        setQrSvg("");
        if (resp.status === "error") {
          setError(resp.message);
        }
        return;
      }
      timerRef.current = window.setTimeout(() => {
        void pollOnce(sid, gen);
      }, resp.status === "need_verify_code" ? 2000 : 800);
    } catch (err) {
      if (genRef.current !== gen) return;
      if (err instanceof DOMException && err.name === "AbortError") return;
      setError(err instanceof Error ? err.message : "轮询扫码状态失败");
    }
  };

  const startQr = async () => {
    stopActive();
    const gen = genRef.current;
    verifyCodeRef.current = "";
    setVerifyCode("");
    setError("");
    setMessage("");
    setLoading(true);
    try {
      const resp = await request<QrStartResponse>(ctx, "/api/dashboard/weixin_channel/qr/start", {
        method: "POST",
      });
      if (genRef.current !== gen) return;
      setQrSvg(resp.qr_svg_data_url);
      setSessionId(resp.session_id);
      setStatus("wait");
      setMessage(resp.message);
      void pollOnce(resp.session_id, gen);
    } catch (err) {
      if (genRef.current !== gen) return;
      setError(err instanceof Error ? err.message : "获取微信二维码失败");
    } finally {
      if (genRef.current === gen) {
        setLoading(false);
      }
    }
  };

  return (
    <div className="config-field" data-testid="weixin-qr-box">
      <span>微信扫码一键绑定（推荐）</span>
      <small>
        {hasToken
          ? "当前已保存微信凭据；如需换绑或会话过期，可重新扫码获取。"
          : "点击下方按钮生成二维码，用手机微信扫码确认后会自动保存 Token 并启用。"}
      </small>
      <div style={{ display: "flex", gap: "0.5rem", alignItems: "center", marginTop: "0.5rem" }}>
        <button
          type="button"
          className="config-primary"
          disabled={loading}
          onClick={() => void startQr()}
        >
          {loading ? "正在获取二维码…" : qrSvg ? "刷新二维码" : hasToken ? "重新扫码绑定" : "生成微信二维码"}
        </button>
        {qrSvg && (
          <button
            type="button"
            onClick={() => {
              stopActive();
              setQrSvg("");
              setSessionId("");
              setStatus("");
              setMessage("");
            }}
          >
            取消扫码
          </button>
        )}
      </div>
      {qrSvg && (
        <div style={{ marginTop: "0.75rem" }}>
          <img
            src={qrSvg}
            alt="微信 iLink 扫码登录二维码"
            width={180}
            height={180}
            style={{
              display: "block",
              borderRadius: "8px",
              border: "1px solid var(--border-subtle, #e2e8f0)",
              background: "#fff",
            }}
          />
        </div>
      )}
      {status === "need_verify_code" && (
        <div style={{ display: "flex", gap: "0.5rem", marginTop: "0.5rem", alignItems: "center" }}>
          <input
            type="text"
            placeholder="输入手机微信显示的验证码"
            value={verifyCode}
            onChange={(event) => {
              const next = event.target.value.trim();
              setVerifyCode(next);
              verifyCodeRef.current = next;
            }}
          />
          <button
            type="button"
            onClick={() => {
              if (sessionId) {
                void pollOnce(sessionId, genRef.current);
              }
            }}
          >
            提交验证码
          </button>
        </div>
      )}
      {message && (
        <small role="status" style={{ display: "block", marginTop: "0.5rem" }}>
          {message}
        </small>
      )}
      {error && (
        <div className="config-error" role="alert" style={{ marginTop: "0.5rem" }}>
          <p>{error}</p>
        </div>
      )}
    </div>
  );
}

export function activate(ctx: WebHostContextV1) {
  return registerForm(ctx, {
    id: "weixin_channel",
    title: "微信消息接入",
    description: "通过腾讯 iLink ClawBot 接入个人微信，扫码即可在微信内直接对话并自动回复。",
    family: "weixin",
    familyLabel: "微信",
    fields: ({ values, change, status }) => (
      <>
        <WeixinQrLoginBox ctx={ctx} hasToken={Boolean(status.has_token)} />
        <Field
          label="iLink Token（手动填写或扫码自动保存）"
          name="token"
          type="password"
          value={values.token}
          change={change}
          required={!status.has_token}
          hint={status.has_token ? "已保存凭据；留空保持不变" : "可直接扫码绑定，或粘贴已有 iLink Bot Token"}
        />
        <Check
          label="显示「对方正在输入…」状态"
          name="enable_typing"
          value={values.enable_typing}
          change={change}
          fallback={true}
          hint="收到消息后通知微信展示输入中提示，回复送达后自动取消"
        />
        <details>
          <summary>高级网络与权限设置</summary>
          <Field
            label="允许的用户 ID（可选）"
            name="allow_from"
            value={Array.isArray(values.allow_from) ? values.allow_from.join(", ") : ""}
            change={(_, value) =>
              change(
                "allow_from",
                String(value)
                  .split(",")
                  .map((s) => s.trim())
                  .filter(Boolean)
              )
            }
            hint="个人微信 ClawBot 默认仅本人可见；如需额外白名单可填 user_id，逗号分隔"
          />
          <Field
            label="iLink API 地址"
            name="base_url"
            value={values.base_url}
            change={change}
            fallback="https://ilinkai.weixin.qq.com"
          />
          <Field
            label="CDN 地址"
            name="cdn_base_url"
            value={values.cdn_base_url}
            change={change}
            fallback="https://novac2c.cdn.weixin.qq.com/c2c"
          />
          <Field
            label="长轮询超时（秒）"
            name="poll_timeout_seconds"
            type="number"
            min={5}
            max={120}
            value={values.poll_timeout_seconds}
            change={change}
            fallback={35}
          />
        </details>
      </>
    ),
  });
}

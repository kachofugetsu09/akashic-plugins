import React, { useEffect, useState } from "react";
import { ActionRow, Field, SecretSlot, SwitchField, usePluginSettings } from "@akashic/plugin-ui/settings";

type TelegramSettings = {
  enabled: boolean;
  allow_from: string[];
  api_base: string;
  timeout_seconds: number;
  stream_enabled: boolean;
  show_tool_calls: boolean;
  group_require_mention: boolean;
  media_group_window_ms: number;
  has_token: boolean;
};

export function SettingsPage() {
  const s = usePluginSettings<TelegramSettings>();
  const [token, setToken] = useState("");
  const [tokenDirty, setTokenDirty] = useState(false);

  useEffect(() => {
    setToken("");
    setTokenDirty(false);
  }, [s.rev]);

  if (!s.data) return s.statusView;
  const d = s.data;
  const dirty = s.dirty || tokenDirty;
  const missingToken = d.enabled && !d.has_token && !token.trim();

  async function save() {
    if (tokenDirty) await s.saveSecret("token", token.trim() || null);
    await s.save();
  }

  return (
    <form onSubmit={(e) => { e.preventDefault(); void save(); }} style={{ display: "grid", gap: 16 }}>
      {s.errorView}
      <SwitchField
        label="启用 Telegram"
        hint="关闭时不连接 Telegram，也不加载轮询资源。"
        checked={d.enabled}
        onChange={(enabled) => s.patch({ enabled })}
      />
      <SwitchField
        label="流式预览回复"
        hint="私聊使用动画草稿实时预览并支持原生停止按钮；群聊低频节流更新，避免刷屏与触发限流。"
        checked={d.stream_enabled ?? true}
        onChange={(stream_enabled) => s.patch({ stream_enabled })}
      />
      <SwitchField
        label="流式展示工具进度"
        hint="在生成期间展示最近 3 步工具调用与结果简注，超过 3 步自动折叠更早步骤。"
        checked={d.show_tool_calls ?? true}
        onChange={(show_tool_calls) => s.patch({ show_tool_calls })}
      />
      <SwitchField
        label="群聊仅在提及或回复时响应"
        hint="在群组与超级群话题中仅当 @机器人、回复机器人消息或发送斜杠命令时才触发。"
        checked={d.group_require_mention ?? true}
        onChange={(group_require_mention) => s.patch({ group_require_mention })}
      />
      <SecretSlot
        label="Bot Token"
        hint="由 @BotFather 创建机器人后获得。"
        configured={d.has_token}
        value={token}
        dirty={tokenDirty}
        placeholder="123456:ABC-DEF..."
        onChange={(value) => { setToken(value); setTokenDirty(true); }}
        onClear={() => s.saveSecret("token", null)}
      />
      <Field label="允许的用户" hint="每行一个 Telegram user_id 或用户名；留空表示允许所有能联系机器人的用户。">
        <textarea
          rows={4}
          value={d.allow_from.join("\n")}
          onChange={(e) => s.patch({ allow_from: e.target.value.split(/\r?\n/).map((v) => v.trim()).filter(Boolean) })}
        />
      </Field>
      <details>
        <summary style={{ cursor: "pointer", fontSize: 13 }}>高级与开发调试项</summary>
        <div style={{ display: "grid", gap: 12, marginTop: 12 }}>
          <Field label="相册合并窗口（毫秒）" hint="同一相册多张图片/文件在此窗口内合并为单条消息（默认 700ms，设为 0 关闭）。">
            <input
              type="number"
              min={0}
              max={5000}
              step={50}
              value={String(d.media_group_window_ms ?? 700)}
              onChange={(e) => s.patch({ media_group_window_ms: Number(e.target.value) })}
            />
          </Field>
          <Field label="请求超时（秒）">
            <input
              type="number"
              min={1}
              step="any"
              value={String(d.timeout_seconds)}
              onChange={(e) => s.patch({ timeout_seconds: Number(e.target.value) })}
            />
          </Field>
          <Field label="自定义 Bot API 地址" hint="仅自建 Bot API Server 或本地模拟测试时修改，默认保持官方 https://api.telegram.org。">
            <input
              value={d.api_base ?? "https://api.telegram.org"}
              onChange={(e) => s.patch({ api_base: e.target.value.trim() })}
            />
          </Field>
        </div>
      </details>
      {missingToken ? <p role="alert">启用前请填写 Bot Token。</p> : null}
      <ActionRow
        dirty={dirty}
        saving={s.saving}
        disabled={missingToken}
        status={s.saved ? "已保存" : undefined}
        onReset={() => { setToken(""); setTokenDirty(false); s.reset(); }}
      />
    </form>
  );
}

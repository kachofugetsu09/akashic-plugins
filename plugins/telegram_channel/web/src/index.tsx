import type { WebHostContextV1 } from "@akashic/web-ui-v1";
import { registerForm, Field, Check } from "@akashic/plugin-kit/configuration";

export function activate(ctx: WebHostContextV1) {
  return registerForm(ctx, {
    id: "telegram_channel",
    title: "Telegram 消息接入",
    description: "接收 Telegram 对话消息并在原对话中提供流式预览与自动回复。",
    family: "telegram",
    familyLabel: "Telegram",
    fields: ({ values, change, status }) => (
      <>
        <Field
          label="Bot Token"
          name="token"
          type="password"
          value={values.token}
          change={change}
          required={!status.has_token}
          hint={status.has_token ? "已保存凭据；留空保持不变" : "在 Telegram @BotFather 中创建机器人获取"}
        />
        <Field
          label="允许的用户"
          name="allow_from"
          value={Array.isArray(values.allow_from) ? values.allow_from.join(", ") : ""}
          change={(_, value) =>
            change(
              "allow_from",
              String(value)
                .split(",")
                .map((s) => s.trim())
                .filter(Boolean),
            )
          }
          hint="填用户名（不含 @）或 user_id，多个用逗号隔开；留空允许所有人"
        />
        <Check
          label="流式预览回复"
          name="stream_enabled"
          value={values.stream_enabled}
          fallback={status.defaults?.stream_enabled ?? true}
          change={change}
          hint="私聊使用动画草稿实时预览并支持原生停止按钮；群聊低频节流更新，避免刷屏"
        />
        <Check
          label="流式展示工具进度"
          name="show_tool_calls"
          value={values.show_tool_calls}
          fallback={status.defaults?.show_tool_calls ?? true}
          change={change}
          hint="在生成期间展示最近 3 步工具调用与结果简注，超过 3 步自动折叠更早步骤"
        />
        <Check
          label="群聊仅在提及或回复时响应"
          name="group_require_mention"
          value={values.group_require_mention}
          fallback={status.defaults?.group_require_mention ?? true}
          change={change}
          hint="在群组与超级群话题中仅当 @机器人、回复机器人消息或发送斜杠命令时才触发"
        />
        <details>
          <summary>高级与开发调试项</summary>
          <Field
            label="相册合并窗口（毫秒）"
            name="media_group_window_ms"
            type="number"
            inputMode="numeric"
            min={0}
            max={5000}
            step={50}
            value={values.media_group_window_ms}
            fallback={status.defaults?.media_group_window_ms ?? 700}
            change={change}
            hint="同一相册多张图片/文件在此窗口内合并为单条消息（设为 0 关闭）"
          />
          <Field
            label="超时时间（秒）"
            name="timeout_seconds"
            type="number"
            min={1}
            step="any"
            value={values.timeout_seconds}
            fallback={status.defaults?.timeout_seconds ?? 30}
            change={change}
          />
          <Field
            label="API 地址"
            name="api_base"
            value={values.api_base}
            fallback={status.defaults?.api_base ?? "https://api.telegram.org"}
            change={change}
            hint="仅自建 Bot API Server 或本地模拟测试时修改"
          />
        </details>
      </>
    ),
  });
}

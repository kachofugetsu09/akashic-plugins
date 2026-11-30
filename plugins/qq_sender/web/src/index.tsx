import type { WebHostContextV1 } from "@akashic/web-ui-v1";
import { Check, Field, registerForm } from "@akashic/plugin-kit/configuration";

export function activate(ctx: WebHostContextV1) {
  return registerForm(ctx, {
    id: "qq_sender",
    title: "QQ 机器人推送",
    description: "配置独立推送能力，供主动提醒与定时通知发送到 QQ 私聊、群聊或频道。",
    family: "qq",
    familyLabel: "QQ",
    fields: ({ values, change, status }) => (
      <>
        <Field
          label="App ID"
          name="app_id"
          value={values.app_id}
          change={change}
          required
          hint="在 QQ 开放平台（q.qq.com）机器人管理页获取的 AppID"
        />
        <Field
          label="Client Secret"
          name="client_secret"
          type="password"
          value={values.client_secret}
          change={change}
          required={!status.has_token}
          hint={status.has_token ? "已保存凭据；留空保持不变" : "填入与 QQ 机器人接入相同的 Client Secret"}
        />
        <Check
          label="启用 QQ Markdown 消息"
          name="markdown_support"
          value={values.markdown_support}
          change={change}
          fallback={false}
          hint="仅在已开通原生 Markdown 权限时开启"
        />
        <details>
          <summary>高级网络设置</summary>
          <Field
            label="OpenAPI 地址"
            name="api_base"
            value={values.api_base}
            change={change}
            fallback="https://api.sgroup.qq.com"
          />
          <Field
            label="OAuth Token 地址"
            name="token_url"
            value={values.token_url}
            change={change}
            fallback="https://bots.qq.com/app/getAppAccessToken"
          />
          <Field
            label="超时时间（秒）"
            name="timeout_seconds"
            type="number"
            value={values.timeout_seconds}
            change={change}
            fallback={30}
          />
        </details>
      </>
    ),
  });
}

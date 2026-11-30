import type { WebHostContextV1 } from "@akashic/web-ui-v1";
import { Check, Field, registerForm } from "@akashic/plugin-kit/configuration";

export function activate(ctx: WebHostContextV1) {
  return registerForm(ctx, {
    id: "qq_channel",
    title: "QQ 机器人接入",
    description: "通过腾讯 QQ 开放平台官方机器人接口（WebSocket / OpenAPI）收发私聊、群 @ 与频道消息。",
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
          hint={status.has_token ? "已保存凭据；留空保持不变" : "在 QQ 开放平台获取的机器人 AppSecret，需配置服务器出口 IP 白名单"}
        />
        <Check
          label="启用 QQ Markdown 消息"
          name="markdown_support"
          value={values.markdown_support}
          change={change}
          fallback={false}
          hint="仅在 QQ 开放平台已开通原生 Markdown 权限时开启；未开通时会自动转为清晰纯文本"
        />
        <Check
          label="私聊显示「对方正在输入…」"
          name="enable_input_hint"
          value={values.enable_input_hint}
          change={change}
          fallback={true}
          hint="收到私聊消息后自动发送 input_notify 输入状态提示"
        />
        <Check
          label="私聊流式打字机输出（需同时开启 Markdown）"
          name="enable_streaming"
          value={values.enable_streaming}
          change={change}
          fallback={false}
          hint="通过 QQ stream_messages 接口逐步输出回复，分片异常时自动回退普通消息"
        />
        <details>
          <summary>高级网络与权限设置</summary>
          <Field
            label="允许的用户 OpenID（可选）"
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
            hint="填写允许交互的 user_openid / member_openid，多个用逗号隔开；留空允许所有人"
          />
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

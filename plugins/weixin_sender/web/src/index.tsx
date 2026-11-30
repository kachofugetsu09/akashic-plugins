import type { WebHostContextV1 } from "@akashic/web-ui-v1";
import { Field, registerForm } from "@akashic/plugin-kit/configuration";

export function activate(ctx: WebHostContextV1) {
  return registerForm(ctx, {
    id: "weixin_sender",
    title: "微信消息推送",
    description: "配置独立推送能力，供主动提醒与定时通知使用（需与微信近期有互动上下文）。",
    family: "weixin",
    familyLabel: "微信",
    fields: ({ values, change, status }) => (
      <>
        <Field
          label="iLink Token"
          name="token"
          type="password"
          value={values.token}
          change={change}
          required={!status.has_token}
          hint={status.has_token ? "已保存凭据；留空保持不变" : "填入与微信接入相同的 iLink Bot Token"}
        />
        <details>
          <summary>高级网络设置</summary>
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

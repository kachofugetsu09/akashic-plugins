import type { WebHostContextV1 } from "@akashic/web-ui-v1";
import { Check, Field, registerForm } from "@akashic/plugin-kit/configuration";

export function activate(ctx: WebHostContextV1) {
  return registerForm(ctx, {
    id: "assistant_identity",
    title: "助手名称与表达",
    description: "设置助手的显示名称和多步任务中的进度提示。",
    family: "agent",
    familyLabel: "对话与智能体",
    switchable: false,
    fields: ({ values, change, status }) => <>
      <Field
        label="显示名称"
        name="name"
        type="text"
        value={values.name}
        fallback={status.defaults?.name}
        change={change}
        hint="显示在左上角导航、对话标题、引用条、引导与系统提示词中；清空并保存可恢复默认 Akashic"
      />
      <Check
        label="在登录页也显示该名称"
        name="expose_on_login"
        value={values.expose_on_login}
        fallback={status.defaults?.expose_on_login}
        change={change}
        hint="未登录时即可见到登录页，默认保留系统名 Akashic 以保护私人称呼"
      />
      <Check
        label="工作时汇报进度"
        name="work_commentary"
        value={values.work_commentary}
        fallback={status.defaults?.work_commentary}
        change={change}
        hint="仅限 Akashic 聊天。多步任务会尽量简短说明进展，实际频率因模型而异，结束后通常收进过程。"
      />
    </>,
  });
}

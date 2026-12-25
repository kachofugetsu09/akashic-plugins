---
name: herdr
description: 在本机和 SSH 远端派发、续跑、查看和审批 Codex、Agy、Claude、OpenCode 任务。
---

# Herdr 多机编排

- 用 `herdr_list` 查机器和窗格。跨机器操作始终带上 `machine_id` 和 `pane_id`。需要现场状态时用 `refresh=true`，待审批可筛选 `status="blocked"`。
- 用 `herdr_spawn` 在 `cwd` 启动，或传 `workspace_id` 复用项目。创建独立 worktree 时同时传 `worktree_branch`。用 `prompt` 交代目标、约束和验收方式。
- 用 `herdr_send` 给已有 Agent 派下一轮任务。新监听会替换该窗格上一条仍在等待的监听。
- 用 `herdr_read` 收取最新对话。传上次的 `next_offset` 增量读取。没有转写时用 `mode="screen"` 查看终端尾部。
- 遇到 `blocked` 或 `blocked_on_start`，先看 `approval` 的问题、选项和危险标记。确认授权后用 `herdr_answer(option=…, expected_fingerprint=…)`，自定义选项可附 `text`。指纹变化时重新读取。启动审批通过后会发送排队的首条指令，无需重发。

## 等待结果

`watching=true` 时结束当前等待，完成、需要输入或异常退出时会话会被唤醒。不要轮询，也不要从终端历史猜测是否完成。回答审批默认重新监听，取消和原始按键默认不监听。若 `watching=false`，检查 `notice`。停止后台监听只取消通知。只有用户要求中断现场时才向目标窗格发送 `herdr_answer(keys=["ctrl+c"])`。不要停止或重启用户的 default 服务。

默认空闲持续 3 秒后复查。多阶段任务可能中途空闲，建议传 `done_file`，并明确要求 Agent **最后一步**创建或更新同一文件。使用目标机器（含 SSH）上的唯一绝对路径。旧文件修改时间未变化时仍会等待。回答审批继续任务时再次传该路径。

## 权限与管理

有明确的型号、速度或推理强度要求时，先用 `herdr_models(machine_id=…, agent_kind=…, query=…)` 查目标机。用返回的准确模型 ID 启动；Agy 的 Hydrogen 各档可能是独立 ID。Codex 只选该型号列出的 `efforts` 和 `speeds`，其中 `persistent` 是推理强度。速度留空继承，`default` 为标准，`fast` / `ultrafast` 会额外消耗额度。不要擅自换成其他型号或更贵的档位。

用 `herdr_configure` 调整已空闲的窗格。核对机器、窗格和 `agent_kind`，Codex 可只改 `effort`。Agy 换型号或 Codex 单独设置 `speed` 会重启 CLI 并续接原会话，须先确认允许重启再传 `allow_restart=true`。不支持的组合不要改用聊天消息尝试。

`permission` 留空沿用原生默认。仅在明确授权 YOLO 时使用 `bypass`，Codex 还会关闭沙箱。

| agent_kind | 权限模式（首项默认） |
| --- | --- |
| codex | on_request、plan、auto_review、never、bypass（别名 yolo） |
| agy | default、accept_edits、plan、auto、bypass |
| claude | default、accept_edits、plan、dont_ask、auto、bypass |
| opencode | default |

管理 SSH 机器用 `herdr machine upsert` / `herdr machine remove`。用 `herdr models` 查询目标机模型，空闲 Codex 切换模型用 `herdr session model`。

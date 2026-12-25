---
name: herdr
description: 在本机和 SSH 远端派发、续跑、查看和审批 Codex、Agy、Claude、OpenCode 任务。
---

# Herdr 多机编排

- 用 `herdr_list` 查机器和窗格。跨机器操作始终带上 `machine_id` 和 `pane_id`。需要现场状态时用 `refresh=true`，待审批可筛选 `status="blocked"`。
- 用 `herdr_spawn` 在 `cwd` 启动，或传 `workspace_id` 复用项目。创建独立 worktree 时同时传 `worktree_branch`。用 `prompt` 交代目标、约束和验收方式。
- 用 `herdr_send` 给空闲 Agent 派下一轮任务。正在工作时用 `herdr_follow`。草稿或菜单占用输入框时先读屏，保留用户现场。提交后未确认开始时先读屏和对话，避免重复派发。新监听只会替换本会话对该窗格的旧监听。
- 只想等已有任务的结果时用 `herdr_follow(pane_id="…")`，无需发送“进度如何”。正在工作就等这轮，空闲就等下一轮，已在等待输入则直接返回问题。每次只通知一次。不同会话可以同时监听。
- `herdr_list` 和 `herdr_read` 返回的 `watch_id` 属于本会话。用 `herdr_follow(pane_id="…", stop_watch_id="…")` 只取消自己的通知，离线时也可操作。
- 用 `herdr_read` 收取最新对话。传上次的 `next_offset` 增量读取。没有转写时用 `mode="screen"` 查看终端尾部。
- 遇到 `blocked` 或 `blocked_on_start`，先看 `approval` 的问题、选项和危险标记。确认授权后用 `herdr_answer(option=…, expected_fingerprint=…)`，自定义选项可附 `text`。指纹变化时重新读取。启动审批通过后会发送排队的首条指令，无需重发。
- 多选题用 `herdr_answer(options=[1, 3], expected_fingerprint=…)` 提交最后希望勾选的所有普通编号。Agy 有 Write-in 时可同时带 `text`，仅需自填时用 `options=[]` 清除原有勾选。不要把自填行当成复选框。跨页问题每页重新读题和指纹。

## 等待结果

`watching=true` 时结束当前等待，完成、需要输入或异常退出时会话会被唤醒。不要轮询，也不要从终端历史猜测是否完成。回答审批默认重新监听，取消和原始按键默认不监听。若 `watching=false`，检查 `notice`。停止后台监听只取消通知。只有用户要求中断现场时才向目标窗格发送 `herdr_answer(keys=["ctrl+c"])`。不要停止或重启用户的 default 服务。

默认空闲持续 3 秒后复查。多阶段任务可能中途空闲，建议传 `done_file`，并明确要求 Agent **最后一步**创建或更新同一文件。使用目标机器（含 SSH）上的唯一绝对路径。旧文件修改时间未变化时仍会等待。回答审批继续任务时再次传该路径。

## 权限与管理

`permission` 留空沿用原生默认。仅在明确授权 YOLO 时使用 `bypass`，Codex 还会关闭沙箱。

| agent_kind | 权限模式（首项默认） |
| --- | --- |
| codex | on_request、plan、auto_review、never、bypass（别名 yolo） |
| agy | default、accept_edits、plan、auto、bypass |
| claude | default、accept_edits、plan、dont_ask、auto、bypass |
| opencode | default |

管理 SSH 机器用 `herdr machine upsert` / `herdr machine remove`。用 `herdr models` 查询目标机模型，空闲 Codex 切换模型用 `herdr session model`。

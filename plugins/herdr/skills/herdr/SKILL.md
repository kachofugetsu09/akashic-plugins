---
name: herdr
description: 与本机或 SSH 远端的外部编码 Agent（Codex/Astra、Agy、Claude Code、OpenCode）讨论、评审、派发、续跑、查看和审批任务。提到找 Astra/Codex 交流或委派时默认走 Herdr，启动前先用 herdr_models 查实时最新模型。
---

# Herdr 多机编排

先找到正确的人和项目。用 `herdr_list(query="项目或名字", refresh=true)` 看工作区、分支和状态，必要时加 `preview=true` 核对最近一轮任务和进展。多个同名窗格先核对机器、目录和任务。用 `watching_only=true` 查当前会话正在等谁。

同一件事优先接着对应的空闲会话聊。新任务另开会话，交代目标、路径、约束、可执行动作和验收依据。对方看不到这边的聊天。工作中只需等回复就旁听；停下来可能是提问、失败或完成，收到回调后用结果核对原目标，再决定是否继续。

- 用 `herdr_list` 查机器和窗格。跨机器操作始终带上 `machine_id` 和 `pane_id`。需要现场状态时用 `refresh=true`，待审批可筛选 `status="blocked"`。返回含各机器内存占用、单窗格 RSS 与 `cleanup_hint`（`stale` / `idle(bg)` / `idle(quiet)`）；遇到 `stale` 堆积可及时用 `herdr_close` 清理，`idle(bg)` 表示存在活跃后台子进程不要误杀。
- 用 `herdr_spawn` 在 `cwd` 启动，或传 `workspace_id` 复用项目。创建独立 worktree 时同时传 `worktree_branch`。用 `prompt` 交代目标、约束和验收方式。
- 用 `herdr_send` 给空闲 Agent 派下一轮任务。默认拒绝向工作中的窗格发送。草稿或菜单占用输入框时先读屏，保留用户现场。审批用 `herdr_answer`。
- 只想等已有任务的结果时用 `herdr_follow(pane_id="…")`，无需发送“进度如何”。正在工作就等这轮，空闲就等下一轮，已在等待输入则直接返回问题。每次只通知一次。不同会话可以同时监听。
- 用户点名 `@herdr:…` 时，凡是需要 `pane_id` 的工具都可直接接收完整提及，可省略机器。提及只定位收件人，具体动作以用户要求为准。过期时重新核对，不按相同标题猜测替代者。
- `herdr_list` 和 `herdr_read` 返回的 `watch_id` 属于本会话。用 `herdr_follow(pane_id="…", stop_watch_id="…")` 只取消自己的通知，离线时也可操作。
- 用 `herdr_read` 收取最新对话。传上次的 `next_offset` 增量读取。没有转写时用 `mode="screen"` 查看终端尾部。
- 遇到 `blocked` 或 `blocked_on_start`，先看 `approval` 的问题、选项和危险标记。确认授权后用 `herdr_answer(option=…, expected_fingerprint=…)`，自定义选项可附 `text`。指纹变化时重新读取。启动审批后检查 `queued_prompt_sent`。为 `true` 时无需重发。为 `false` 且仍需审批时，首条指令留在队列里，核对下一题后继续回答。若返回 `startup_timeout`，首条指令未发出且已撤销排队，先用 `herdr_read` 确认现场，等 Agent 就绪后用 `herdr_send` 派发，不要空等回调。
- 多选题用 `herdr_answer(options=[1, 3], expected_fingerprint=…)` 提交最后希望勾选的所有普通编号。Agy 有 Write-in 时可同时带 `text`，仅需自填时用 `options=[]` 清除原有勾选。不要把自填行当成复选框。跨页问题每页重新读题和指纹。

## 工作中补充消息

仅在需要改变任务或安排下一步时，给具名的 Codex、Claude Code 或 Agy 指定 `when_busy`。只发普通消息，不发命令或控制字符。只想等结果时用 `herdr_follow`。

- 当前任务要纠偏时，用 `herdr_send(pane_id="…", text="先保留旧接口，暂不删文件", when_busy="steer")`。
- 需要下一轮再做时，用 `herdr_send(pane_id="…", text="结束后补一份迁移说明", when_busy="queue")`。

按回执的 `delivery` 判断本次投递方式。`direct` 表示发送时已空闲，`queue` 表示排队，`steer` 表示已提交当前轮补充。Codex 使用 Enter 插话、Tab 排队。Claude Code 和 Agy 先排队，只有确认本次消息可单独送出时才尝试立即发送。Agy 还须显示 Alt+M 提示。若插话退回排队，查看 `notice`，不要重发。投递成功不代表模型已执行。

`watch_reused=true` 时沿用本会话原监听，省略 `done_file` 即可保留原文件和基线，`notify=false` 也不会取消它。不同的完成文件会被拒绝。监听仍按原完成条件触发一次，排队的后续任务需要另行验收时，请核对回执后再旁听。粘贴滞留或送达未确认时，先用 `herdr_read(mode="screen")` 和对话核对，不要重复发送或盲按回车。

## 等待结果

同时委托多人时，先逐个派发，再结束本轮。每次只取通知列出的回执。若返回 `still_watching`，其中是当前会话还在等的成员，各自会再通知。只汇总用户所问的任务，其他监听可以继续。

回调到达后，按通知里的 `machine_id`、`pane_id` 和 `watch_id` 调用 `herdr_read`，收取这次监听期间的对话。后来同一窗格的新消息不会混入已落定的结果。需审批或提示无法确认范围时，去掉 `watch_id` 查当前现场，区分本轮证据与后续消息。

`watching=true` 时结束当前等待，完成、需要输入或异常退出时会话会被唤醒。不要轮询，也不要从终端历史猜测是否完成。回答审批默认重新监听，取消和原始按键默认不监听。若 `watching=false`，检查 `notice`。停止后台监听只取消通知。只有用户要求中断现场时才向目标窗格发送 `herdr_answer(keys=["ctrl+c"])`。不要停止或重启用户的 default 服务。

默认空闲持续 3 秒后复查。Agy 输入框上方仍显示转动的步骤进度或待发送队列时，监听会继续等待，待这些提示消失后重新计算空闲时间。多阶段任务可能中途空闲，建议传 `done_file`，并明确要求 Agent **最后一步**创建或更新同一文件。使用目标机器（含 SSH）上的唯一绝对路径。旧文件修改时间未变化时仍会等待。回答审批继续任务时再次传该路径。

## 权限与管理

启动或切换模型前，先用 `herdr_models(machine_id=…, agent_kind=…, query=…)` 查目标机实时模型列表，优先选择对应系列的最新可用版本（例如提到 Astra 就选当前最新的 `gpt-*-astra`），不依赖记忆里的旧版本号。用返回的准确模型 ID 启动；Agy 的 Hydrogen 各档可能是独立 ID。Codex 只选该型号列出的 `efforts` 和 `speeds`，其中 `persistent` 是推理强度。速度留空继承，`default` 为标准，`fast` / `ultrafast` 会额外消耗额度。不要擅自换成其他型号或更贵的档位。

用 `herdr_configure` 调整已空闲的窗格。核对机器、窗格和 `agent_kind`，Codex 可只改 `effort`。Agy 换型号或 Codex 单独设置 `speed` 会重启 CLI 并续接原会话，须先确认允许重启再传 `allow_restart=true`。不支持的组合不要改用聊天消息尝试。

`permission` 留空沿用原生默认。仅在明确授权 YOLO 时使用 `bypass`，Codex 还会关闭沙箱。

| agent_kind | 权限模式（首项默认） |
| --- | --- |
| codex | on_request、plan、auto_review、never、bypass（别名 yolo） |
| agy | default、accept_edits、plan、auto、bypass |
| claude | default、accept_edits、plan、dont_ask、auto、bypass |
| opencode | default |

管理 SSH 机器用 `herdr machine upsert` / `herdr machine remove`。用 `herdr models` 查询目标机模型，空闲 Codex 切换模型用 `herdr session model`。

---
name: herdr
description: 通过 Herdr 多机器编排空间管理本机与 SSH 远端上的 Codex、Agy、Claude 等编码 Agent 会话。
---

# Herdr 多机器空间

当用户要在本机或远端 SSH 机器上查看、新建、续跑或审批编码 Agent 会话时，优先使用 `herdr.*` 操作：

- `herdr fleet`：查看全部已配置机器、项目（workspace）与 Agent 会话状态（含 `blocked` 审批提醒）。
- `herdr models --machine-id <id> --kind <运行器>`：实时读取目标机器的可用模型和查询状态，与网页模型列表走同一条路径；省略 `--machine-id` 时查本机。
- `herdr machine upsert` / `herdr machine remove`：增改或移除 SSH 远端机器（支持 SSH config 别名如 `hua-home`）。
- `herdr project create` / `herdr session create`：在指定机器与目录（可选新建 git worktree）启动 `codex`、`agy`、`claude` 或 `opencode`。
- `herdr session model --machine-id <id> --pane-id <id> --model <id> [--effort <档位>]`：仅给空闲、输入框为空的交互式 Codex 会话换模型，不改变全局默认。
- `herdr chat` / `herdr prompt` / `herdr answer`：增量读取结构化对话记录、发送后续指令、或响应 `blocked` 交互确认卡片。

注意：
- 不要手动杀掉用户正在运行的 `default` Herdr 服务。
- 若会话处于 `blocked` 状态，先通过 `herdr chat` 读取结构化审批选项，再决定提交或转请用户确认。

浏览器使用 Core 的正式阅读区与输入卡；Herdr 只提供机器、项目、运行器、审批与转写。模型列表按所选机器读取，未安装、未登录与目录不支持分别提示。既有 Codex 会话可从输入区切换模型，仅影响该会话后续回复；未确认切换会报错。其他运行器的既有窗格暂不支持从网页换模型。

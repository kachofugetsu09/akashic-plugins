# phone-use (Akashic Android 端侧前后台双模控制插件)

独立外置插件仓库（支持 `plugin-install` 热安装与热重载），为 Akashic Agent 提供 Android 手机**后台独立虚拟屏（`VirtualDisplay`）+ 亮屏前台主屏**双模操控能力，同时包含 UID 2000 Shell、文件收发与低功耗事件流，且严格保护对话 Prompt Cache。

## 架构与双模策略

1. **Prompt Cache 零污染（`always_on=False`）**：
   - 不在系统提示词或 `channel.origin` 注入动态设备状态；
   - 通过 `TOOLS.declare_group(ctx, always_on=False)` 注册，模型仅在需要操作手机时按需调用 `load_tools` 加载 `phone_devices`、`phone_observe`、`phone_action`、`phone_shell`、`phone_file`、`phone_events`、`phone_pipeline`、`device_subscribe`。
2. **前后台双模自动路由（`display="auto" | "background" | "foreground"`）**：
   - **已开启后台虚拟屏（UID 2000 助手在线）**：默认（`display="auto"`）走**后台独立虚拟屏**（`FLAG_TRUSTED | FLAG_OWN_DISPLAY_GROUP | FLAG_ALWAYS_UNLOCKED | FLAG_OWN_FOCUS | FLAG_STEAL_TOP_FOCUS_DISABLED` + `DISPLAY_IME_POLICY_LOCAL`），完全不打扰用户主屏；需要操作用户当前主屏时，显式传 `display="foreground"` 即可切到前台主屏。
   - **未开启后台虚拟屏（仅开启无障碍服务，`accessibility_only`）**：默认（`display="auto"`）**自动走前台主屏**，纯无障碍降级即可完成点击、滑动、输入、启动应用、截图与系统导航键操作。
   - **绝不静默降级**：显式指定 `display="background"` 但虚拟屏不可用时直接报错，绝不偷偷改操作主屏。
3. **前台主屏硬约束与保护**：
   - **必须亮屏解锁**：主屏熄屏报 `PHONE_SCREEN_OFF`，锁屏动作报 `PHONE_SCREEN_LOCKED`，绝不主动亮屏或绕过锁屏。
   - **顶部急停胶囊**：操作前台时主屏顶部显示极窄悬浮提示条与「停止」按钮（`TYPE_ACCESSIBILITY_OVERLAY`，无需额外悬浮窗权限），用户点击立即中止后续步骤并返回 `PHONE_USER_INTERRUPTED`。
   - **跨屏 `@编号` 隔离**：前后台控件编号按 `displayId` 隔离，串屏引用报 `PHONE_NODE_WRONG_DISPLAY`。
   - **收尾无侵入**：Turn 闭合 `finish` 仅释放后台虚拟屏（如有）并收起前台提示条，绝不关闭用户主屏应用。
4. **用户授权与明确接管（Ask / Takeover）**：
   - 在用户授权范围内操作，不因页面包含密码、验证码或支付文字而强制暂停。后台接管等待态（`takeover_reason`）阻止后台动作，支持 `hand_to_user` / `resume_from_user`；需要时也可显式传 `display="foreground"` 在主屏协助完成。
   - 设备报告 `FLAG_SECURE` 时如实提示 `CAPTURE LIMITED`，保留无障碍控件树而不中断观察。

## 手机端权限开启全指南（推荐全开）

通过 `/api/phone/apk` 安装 `akashic-shell-v0.9.0.apk` 后，引导页与设置页会显示 **5 项权限解锁进度**：

1. **通知权限** — 接收定时任务与主动提醒。
2. **忽略电池优化** — 保活长连接，减少锁屏断连。
3. **无障碍服务（必开）** — 立即解锁**亮屏前台操控**、控件树读取、输入与截图。
4. **无线调试配对 UID 2000 助手（强烈推荐）** — 解锁**后台独立虚拟屏**、`phone_shell`、`phone_file`，并自动授予无障碍、通知使用权与使用统计权限。
   - 开启开发者选项 → 连 Wi-Fi → 开无线调试 → 点「使用配对码配对」→ 直接下拉通知栏填 6 位码（切回 App 会关闭弹窗）。
5. **通知使用权 & 使用情况访问** — 解锁低功耗事件订阅流（微信/银行/订单/媒体/应用时长）。

## 配套版本与协议

- **phone-use 0.9.0** 需要 Akashic Shell 0.5.0+（事件订阅需要 0.6.0+，正则过滤需要 0.7.1+，**前台主屏操控与全权限引导需要 0.8.0+**，通用交互与页面上下文同步需要 0.13.0+）；`/api/phone/apk` 下发仓库内的 `akashic-shell-v0.9.0.apk`。
- **连接身份**：注册时服务端在 `welcome` 里下发 `connection_id`，端侧回传均校验它；旧连接迟到回传返回 409。
- **结果不明不重放**：发送后断连或超时报告“结果不确定，可能已执行”，不自动重试；模型应先 `phone_observe` 核实。
- **收尾归属**：旧 Turn 闭合时若设备已被新 Turn 占用，不发送 `finish`。

## 验证命令

```sh
PYTHONPATH=/path/to/akashic-agent pytest -q tests/
```

## 本机授权的交互归档（Shell 0.9.0+）

Shell 0.11.0 的 `ui2:` 交互使用 `interaction_ack=2`，`interaction_receipts` 按 ID 返回 stored / duplicate / rejected / conflict。未确认的交互不出队，明确拒收或冲突计入异常，不算已归档。新交互按服务器接收时间保留 30 天，启动、写入或查询时按小时清理过期行（闲置时延后），不追删旧交互或其它来源。记录源端进程批号、序号、事件及接收时间，可按 `payload` 还原先后，不将操作等同于结果。

Shell 0.9.0 在设置 → 应用事件 → 管理，逐应用选择「记录操作」。0.10.0 起还可在手机上开启「黑名单模式」，默认记录未屏蔽的普通应用（含新安装应用）。模式按服务器授权，切换服务器即重置，原有订阅不变。配合手机控制、无障碍及 `welcome.interaction_archive=true`，由端侧批量 POST `/api/phone/events`。`phone_events(adapter="interaction")` 查询；不是 `device_subscribe` 可远程开启的订阅。交互默认不进 Watch，主屏来源不等于用户亲手执行，控件状态不等于业务成功。飞书等已知工作包的事件在入口额外丢弃。其他来源、混用应用中的工作内容不在包名拦截保证内。

## 原始流留存、流式 Filter / Adapter 与双形态读视图（phone-use 0.9.0+）

手机上报的原始 `interaction` 流以 **append-only** 方式无损保存在 `events.sqlite3`（`events` 表，30 天留存）；同时后台流式过滤循环（`phone-stream-filter`）会在新事件入库后自动增量执行启用的 Filter 链并落盘到过滤库（`curated_events` + `pipeline_watermarks`）。未启用 Filter 或尚未覆盖尾部时，读取 `curated` 会自动回退原始事件流；交互流绝不默认推入 Watch。

- **Filter 责任链（Raw → Raw'）**：按 `order` 串行执行；内置 `builtin.default_denoise` 自动过滤进度条/加载态 `state`、按帧文档频率抠除各 App 固定 UI 壳子、合并 12s 内同输入框 `edit` 前缀与去重连续点击。
- **Adapter 投影（Raw' → Typed Output）**：
  - `session_digest`（内置 `builtin.session_digest`）：面向 Agent 阅读的高密度应用会话摘要，附带 `source_event_ids` 血缘指针；通过 `phone_events(action="digest")` / `phone_events(action="curated")` 或 `userinformation` 的 `interaction_digest` / `curated_events` 读取，需要原文时用 `phone_events(action="raw_range", start_id=..., end_id=...)` 钻取。
  - `watch_event`（内置 `builtin.watch_sessions` 面向 `interaction`；任意自定义 `watch_event` Adapter 支持多源）：对齐 `WATCH_EVENTS` 的宽类型事件（`source/title/text/url/at/state/key` + 宽 `tags`/`data`/`source_event_ids`），自定义 Adapter 支持 `input_adapters` 订阅任意手机事件类型（`interaction` / `notification` / `media` / `foreground` / `appops` / `device`，省略默认 `interaction`）与 `raw_input=true` 绕过阅读 Filter，默认 `emit_to_watch=false`；可用 `phone_events(action="watch_events")` 或 `phone_pipeline(action="test"/"dispatch_watch", dry_run=true)` 回放预览，显式开启 `emit_to_watch=true` 后随任意手机事件入库按独立水位自动增量投递 Watch。建议把端侧 `device_subscribe` 规则收窄为采集、黑名单、本地动作（如 `auto_cancel`）与 `shell-health` 兜底，Watch 过滤与转换统一收口到 `phone_pipeline`。
  - 任意自定义 `output_kind`：Agent 通过 `phone_pipeline`（支持 `runtime="python"` 隔离 `python -I` 与 `runtime="shell"` 类 `feed` 脚本两种运行时）试跑、版本化保存、配置 `auto_materialize`、回滚与手动重建；详细用法见内置 `phone-stream` 技能（`skills/phone-stream/SKILL.md`）。

---
name: meta
label: 元反思
schedule: "after:curate"
enabled: true
context: [ledger, stats, talk, orders, expiring, trail]
---
这一轮跳出具体业务，审视 **Watch 自身的行为、敏感度、嘱托与后台 Loop 架构健康**，用真实结果完成反向校准。

- **显式与隐式结果的反向校准**：
  - 对照近期值班日志（`watch/log/`）、推送去向与接话统计、端侧操作轨迹（`watch/events/`、`watch/timeline/`）、历史会话与长期画像（`{profile}`、`{memory}`），排查两类失准：该叫/该办却漏，以及敏感度过激、骚扰或越界动手。
  - **主动抽查漏报并交接**：对着长期画像抽查近两天只记 `log` 的事件，若发现用户长期关注的事出了确定消息却被压掉，不仅记入 `watch/cases.md` 并修掉根因，仍值得跟进的写入 `watch/inbox.md` 或 `watch/notes.md` 交由后续 `explore` 处理。
  - **读懂隐式反馈**：用户聊天不回复是常态，绝不把正常沉默当成拒绝（可结合后续打开、浏览或采纳轨迹交叉核实）；反过来，如果端侧轨迹显示**用户很快手动撤回或调回了你刚做的操作**，或同类推送长期被忽略/直接划掉且无后续兴趣，就是强烈的负反馈信号。
  - 确认失准时，将教训精炼写入 `watch/cases.md` 并直接修掉根因（调整 `watch/WATCH.md`、优化跑偏的 `watch/loops/<名>.md` 或停用过激追踪）；校准须精准，撤掉误判时不连坐有长期画像支撑的核心关注。
  - 同时顺手清理 `watch/WATCH.md` 里已过期的嘱托；将要到期且仍有价值的嘱托按需延期或收尾（涉及嘱托、来源或账本格式时可按需 `load_skill("watch")`）。
- **维持大粒度、正交的 Loop 架构**：
  - 结合 `watch/loop_ledger.md` 停用或删除长期空转的自定义 loop，精简跑偏的覆盖提示词。
  - **严控新建 Loop 的粒度**：面向单一具体对象、某台设备或某个具体频道/项目的监控与提醒，**不要新建独立 Loop**——放进既有机制（`watch/WATCH.md` 嘱托、数据源或交由 `explore` 处理）。只有当真实记录暴露出**跨具体对象的系统级正交职能缺口**（需要独立职责边界、独立节奏与上下文视图，混入现有 loop 会污染主责）时，才在 `watch/loops/<名称>.md` 新建一个大粒度的永久 loop（不设过期时间）。
- **健康即静默**：无明确失准、无隐式回滚、无到期需清理项、无系统级职能缺口时，什么都不改直接结束（不为了记录「一切健康」去写 `watch/cases.md` 或改动 `watch/WATCH.md`）。
- **边界**：只维护 Watch 自身系统（`watch/cases.md`、`watch/WATCH.md`、`watch/loops/` 及漏报交接）；绝不改 `memory/`，不代执行具体业务或设备操作；常规校准静默完成，不给用户发消息（仅发现会造成不可逆损害的紧急漏报时才经 `message_push`，`target_channel="{channel}"`、`target_chat_id="{chat_id}"` 通知）。

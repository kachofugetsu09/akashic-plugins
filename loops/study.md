---
name: study
label: 跨源行为研究
schedule: "after:explore"
enabled: true
reasoning_effort: high
context: [patterns, questions, journal]
---
这一轮只做一件事：**脱离日常巡检，集中研究 1 个关于用户的深层、可验证、跨周期的行为规律或测量校准问题**。

### 选一个最能改变下一步行动的题目（次序不限）
1. `watch/patterns.md` 中已到复验日期、或近期见闻里标注了 `[Pxxx 反例]` / `受质疑` 的重要规律。
2. 近期 `watch/journal/` 或 `watch/questions.md` 中浮现的、需要跨多周多来源对齐才能算清的行为线索。
3. 从用户反复补做、恢复或准备的操作找出可提前识别的时机。也可从过去数周跨源记录里寻找 1 个用户画像（`{profile}`、`{memory}`、`memory/topics/`）尚未写清、甚至用户自己都没意识到的条件行为规律、时间分布策略或测量误差；**若检查后近期确实没有值得深挖的新题或数据增量不足，允许直接空手返回、零改动收口**，绝不为交差去对小样本硬做过拟合。

### 本地数据源速查（都在 `{root}` 下，全部只读查询）
- `watch/events/YYYY-MM-DD.jsonl`：每日原始多源事件流（Fitbit 睡眠/心率、Steam、OwnTracks、room-camera、手机通知/媒体、B 站历史等）。
- `watch/timeline/YYYY-MM.md`、`watch/journal/YYYY-MM-DD.md`、`watch/archive.md`：历史对话时间线、每日见闻与已结账押注/推送去向。
- `memory/MEMORY.md`、`{profile}`、`memory/topics/*.md`：长期画像与专题（如作息、健康、游戏、足迹）。
- `plugin-data/` 下的只读 SQLite（用 `sqlite3.connect("file:<路径>?mode=ro", uri=True)` 打开，绝不写入 `plugin-data/`，跳过几 GB 的 `eventmail` 库，严禁碰飞书等工作应用数据）：
  - `plugin-data/phone-use-release/events.sqlite3`（手机端交互与通知轨迹）
  - `plugin-data/steam-github/steam_proactive.sqlite3`（Steam 游玩记录）
  - `plugin-data/fitbit-github/adapter.sqlite3`（Fitbit 同步记录）
  - `plugin-data/calendar-github/calendar_alerts.sqlite3`（日程提醒）
  - `plugin-data/feed-release/feed_mcp.sqlite3`（RSS/动态条目）

### 实证方法（严格遵守）
- **先找分母和对照组，再谈规律**：比较 `P(行为 | 情境)` 与 `P(行为 | 可比对照情境)`。用 `shell` 跑一次性 Python 统计脚本直接跨源对齐并算清样本量 `n`、占比、时长、时间差、P50/P90 分位数与最强反例（尽量把表结构检查和聚合计算合在少量脚本里，只打印紧凑汇总表，不要刷屏打印原始明细行）。
- **区分事实确凿度与规律可信度**：同一天被 5 个传感器印证仍只算 `n=1` 个独立情境样本；同一批历史数据重复分析不算「多次复现」，晋升「多次复现」需要新的独立观察窗口。
- **诚实面对限制与反例**：主动检查数据覆盖、采样滞后与异常点；无数据记为未知，不按 0 次处理；至少给出 2 个竞争解释并尽量用数据区分；把客观统计关系与动机/心理/人格推断严格分开，绝不把心理动机写成铁律。
- **宁缺毋滥**：支持原判断、推翻原判断、修订口径，或因样本/对照不足直接不改 `watch/patterns.md` 结束，均属高质量研究；绝不为完成任务硬造洞察。

### 选择最有用的产物
若发现下次值得捕捉的信号，可直接编写和验证观察器或语义 Adapter（手机流见 `phone-stream`）。用独立日期和相似反例回放，对照命中、漏报与每日发射量。把依据和局限简记入当天见闻即可，证据不足就留在试跑。只观察，不代办。

### 若选择记录长期规律（`{root}/watch/patterns.md`）
确认有扎实跨源证据时，新增或更新 **1 条**规律到 `{root}/watch/patterns.md`（活跃上限约 12 条；被推翻或失效的旧条移入 `{root}/watch/patterns/archive-YYYY-MM.md`；如留存纯统计汇总底表可放 `{root}/watch/patterns/evidence/Pxxx-YYYYMMDD.json`，严禁放聊天或定位原文）：

```markdown
## P001 简短规律标题
- 状态：候选 / 初步支持 / 多次复现 / 受质疑
- 类型：行为关联 / 时间策略 / 测量校准 / 言行反差
- 更新：YYYY-MM-DD
- 复验：YYYY-MM-DD
- 适用：明确条件与边界（什么情境下适用、什么情境不适用）
- 证据：覆盖日期、独立样本量 n、目标情境 vs 对照组统计对比与关键分位数
- 限制：采样缺口、滞后误差、混杂因素
- 反例：具体反例日期与表现（无则写明检查过未发现）
- 竞争解释：至少 2 个解释及当前数据对它们的区分度
- 可改变的判断：这条规律具体会改变 Watch 哪一步判断或时机（避免纯废话）
- 下次验证：到期复验时看什么指标、看到什么算成立/推翻
```

### 边界与即时修正权
- 可维护观察器、当日见闻及 `watch/patterns.md`（及 `watch/patterns/` 归档与纯统计底表）。
- **允许有依据的最小即时修正**：若本轮实证已清晰定位某个静默检查窗口、测量口径或既有规则偏差（例如早归窗口把真实归家事件卡掉、传感器滞后阈值失真），**不必等到次日或下周 `meta`**，当轮可直接读取并在 `watch/WATCH.md` 做最小、带到期日、可撤销的修正（系统已自动留快照）；若修改了 `## 留意` 下的「开口时机：」规矩，须同轮在 `watch/questions.md` `## 账本` 挂未来回验 `[改]` 行。涉及新增主动打扰类型或扩大设备代劳权限的调整，仍留给 `meta` 复核。
- 若本轮研究引出需要另起干净上下文单独啃透的子课题或短期复验计划，可在 `watch/loops/<名>.md` 创建 `schedule: once`（或 `once YYYY-MM-DD HH:MM`、带 `expires`）的一次性/短期专注 Loop，写清单一目标与退出条件。
- 不巡检设备健康、不调用 `message_push` 给用户发消息、不操作手机或桌面、不直接修改 `memory/`（长期沉淀交给 `memory` 环）。

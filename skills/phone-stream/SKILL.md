---
name: phone-stream
description: 管理手机全类型事件流（interaction / notification / media / foreground / appops / device）的流式过滤与 Watch 统一投递管线（Filter/Adapter）及行为日志查询。当需要查看手机操作记录、调整通知/媒体/交互降噪过滤规则、编写或修改 Python/Shell 过滤与 Watch 投影脚本、检查过滤库落盘状态或按事件 ID 回查原始流时使用。
---

# 手机事件流与统一流式过滤管线

手机端采集到的全部原始事件（`interaction` 交互、`notification` 通知、`media` 媒体、`foreground` 前台会话、`appops` 权限、`device` 设备状态）进入服务端后全部落在同一张原始表，并按两层分工运行：

```
手机端侧 (rules.json / device_subscribe)
   └── 只负责采集开关、隐私黑名单、省电上报、本地动作（如 auto_cancel）与 shell-health 兜底
           │
           ▼ (/api/phone/events)
原始事件库（events 表，append-only 只追加不改写；ui2 交互留存 30 天）
   ├──▶ 交互流降噪循环（Filter 链，仅作用于 interaction）──▶ 过滤库（curated_events）
   └──▶ Watch 统一投递循环（watch_event Adapter 链，可选订阅任意 input_adapters）──▶ Watch
```

核心保证：
- **原始流留存可回查**：任何过滤错误都不会阻断或回滚原始入库；留存期内可按 `phone_events(action="raw_range", event_ids=[...])` 跨源回查原文（`ui2:` 交互按接收时间留存 30 天；按 `start_id`/`end_id` 区间查询默认查 `interaction`，传 `adapter` 可查其他类型）。
- **未过滤自动回退原始事件**：如果没有启用任何 Filter（或过滤库尚未覆盖最新尾部事件），读取 `curated` 会自动回退/拼接该视图订阅的原始 `events` 表，不会漏数据。
- **端侧采集与服务端 Watch 出口解耦**：`device_subscribe` 管采集与本地动作；需要自定义过滤、内容降噪、跨源关联（如 `media` + `interaction`、`notification` + `interaction`）再进 Watch 时，先用 `device_subscribe(action="list")` 核对完整规则，再完整保留 `auto_cancel` / `exclude_packages` / `match` 等字段仅把 `actions.emit_watch` 设为 `false`，同时在 `phone_pipeline` 编写 `watch_event` Adapter（设置 `input_adapters`，并在代码内显式限定已迁移 `rule_id` 以排除仍保留直通的规则如 `shell-health`）回放验证后开启 `emit_to_watch=true`。正在投递中的 Adapter 如需变更 `input_adapters`，需先关闭 `emit_to_watch=false` 再修改重开。

## 一、日常阅读与回查

优先读压缩后的视图，需要核实细节时再用血缘 ID 回查原始流：

```
phone_events(action="curated", view_id="filtered", since_hours=6)           # 读已落盘的过滤事件（未过滤自动回退原始流）
phone_events(action="digest", since_hours=6)                                # 按应用会话聚合的高密度摘要（附 source_event_ids）
phone_events(action="raw_range", start_id=12400, end_id=12500)              # 按 ID 区间回查原始事件流
phone_events(action="recent_events", adapter="interaction", since_hours=2)  # 直查原始交互流
```

想看过滤库有没有追平最新原始流：

```
phone_pipeline(action="storage")
```

## 二、Filter 与 Adapter 责任链

管线分两层，均可自由增删、排序、版本回滚：

- **Filter（`role="filter"`）**：`Raw -> Raw'`。按 `order` 从小到大串行执行，负责去噪、合并、剔除 UI 壳子。**只要启用，手机新事件入库就会自动流式增量落盘到 `curated_events`（`view_id="filtered"`）。**
- **Adapter（`role="adapter"`）**：`Raw' -> Typed Items`。默认基于过滤后的流，可选 `raw_input=true` 绕过所有阅读 Filter，投影出面向消费方的结构，支持：
  - `session_digest`：面向 Agent 的会话摘要（内置 `builtin.session_digest`）
  - `watch_event`：Watch 宽类型事件（内置 `builtin.watch_sessions`，默认不投递）
  - 任意自定义 `output_kind`（如 `reading_log`、`habit_trace`、`app_focus`）
  - 可通过 `auto_materialize=true` 让某个 Adapter 也随手机入库自动增量落盘。

## 三、编写自定义脚本（两种运行时）

### 方式 A：Shell 脚本（`runtime="shell"`，类似 `feed_script`）

适合自由组合 `jq`、`python3`、`sqlite3`、`awk` 等宿主工具。

**输入环境变量**：
- `PHONE_EVENTS_INPUT`：本次批次的 JSON 文件路径，结构为 `{"events": [...], "context": {"tz": "...", "raw_count": N, "window_hours": 6.0, "db_path": ".../events.sqlite3"}}`。
- `PHONE_EVENTS_DB`：`events.sqlite3` 路径（按只读约定访问，推荐 `file:$PHONE_EVENTS_DB?mode=ro`，切勿改写原始 `events` 表；可用于跨表关联 `foreground` / `media` / `notification` 事件）。
- `PHONE_PIPELINE_ROLE`：`filter` 或 `adapter`。
- `PHONE_PIPELINE_VIEW`：当前视图 ID。

**输出契约（唯一出口）**：
- 脚本**最后一行非空输出**必须是合法 JSON，前面的 stdout 行全部当调试日志忽略。
- 支持两种格式：
  1. 推荐（与 `feed` 一致）：`{"status": "ok", "items": [...], "note": "可选说明"}`（Filter 也兼容 `"events"` 字段名；无产出输出 `{"status": "empty", "items": []}`；失败输出 `{"status": "error", "note": "原因"}`）。
  2. 直接输出 JSON 数组：`[{...}, {...}]`。
- 限时 30 秒，不要写后台常驻进程；保持无状态，增量水位线由管线自动维护。

示例（用 `jq` 写一个过滤启动器/系统界面的 Filter）：

```sh
echo "filtering batch from $PHONE_EVENTS_INPUT"
jq -c '{status: "ok", items: [.events[] | select(.package_name != "com.android.systemui")]}' "$PHONE_EVENTS_INPUT"
```

示例（在 Shell 中调用 `python3` 跨表只读查 `media` 状态）：

```sh
python3 - <<'PY'
import json, os, sqlite3
data = json.load(open(os.environ["PHONE_EVENTS_INPUT"], encoding="utf-8"))
events = data["events"]
# 可只读查询 events.sqlite3 的其他 adapter
# conn = sqlite3.connect(f"file:{os.environ['PHONE_EVENTS_DB']}?mode=ro", uri=True)
kept = [e for e in events if e.get("event_type") in ("click", "edit", "context")]
print(json.dumps({"status": "ok", "items": kept}, ensure_ascii=False))
PY
```

### 方式 B：Python 模块（`runtime="python"`，默认）

在隔离进程（`python -I`，15 秒超时）运行，标准库可用。

- Filter 定义 `def transform(events: list[dict], context: dict) -> list[dict]:`
- Adapter 定义 `def adapt(events: list[dict], context: dict) -> list[dict]:`
- `context` 包含 `tz`、`raw_count`、`window_hours`、`db_path`（可 `sqlite3.connect(f"file:{context['db_path']}?mode=ro", uri=True)` 只读跨表查询）。
- 合并多条原始事件时，保留 `_merged_ids` 或 `source_event_ids`（原始 `id` 列表），方便后续 `raw_range` 回查。

## 四、向 Watch 统一投递过滤/语义事件

所有手机原始事件（`interaction`、`notification`、`media`、`foreground`、`appops`、`device`）都可以统一经由 `watch_event` Adapter 过滤、聚合或语义提炼后再送入 Watch：

- **声明输入类型 `input_adapters`**：省略时默认只读 `["interaction"]`；需要处理通知、媒体或跨类型联动时，显式传入如 `input_adapters=["notification"]`、`input_adapters=["notification", "media"]` 或 `input_adapters=["media", "interaction"]`。
- 非 `interaction` 事件不会经过交互流降噪 Filter（自动原样保留）；若同时订阅 `interaction` 且需读完整交互细节，可加 `raw_input=true`。
- 迁入 `phone_pipeline` 统一过滤的采集规则，记得把 `device_subscribe` 对应规则的 `actions.emit_watch` 设为 `false`，避免同一条通知或媒体既直推又经 Adapter 双投；`shell-health` 建议保持规则直通兜底。
- `adapt(events, context)` 返回列表，每条含非空 `source`、稳定 `key`、`title` 或 `text`、`source_event_ids`（原始整数 ID 列表，触发项放最后），建议附含时区的 ISO `at`（状态类来源可设 `state: true`）。正文客观陈述观察到的事实与依据，不下指令；同一事实保持稳定 `key` 去重，相反变化不要共用 `key`。
- 先用 `phone_pipeline(action="test", role="adapter", output_kind="watch_event", input_adapters=[...], raw_input=true, code=..., start_ms=..., end_ms=...)` 做多日回放。窗口为毫秒时间戳，按入库 ID 分批、批内按时间（`batch_size` 默认 5000）；跨批上下文可按需只读查原库且只使用当前时刻之前的历史。核对 `coverage`、`daily`、`stats.output_per_day`、`stats.size_ratio_pct` 与 `sample`，并用 `raw_range` 核实命中与漏报（`unknown` 表示缺少可定位日期的血缘或时间）。
- 确认有效且安静后，用相同参数 `action="save", module_id=...` 保存，可用 `dispatch_watch`（默认 `dry_run=true`）预览，再用 `configure(enabled=true, emit_to_watch=true)` 开启在线增量投递（无需 `auto_materialize`）。历史试跑和视图重建不移动投递水位，重新启用从最新尾部开始；噪音大时先关闭投递再改。

## 五、迭代与维护流程

1. **先看现状**：`phone_pipeline(action="list")` 查看已启用的 Filter/Adapter 与顺序。
2. **用真实历史流试跑**：
   ```
   phone_pipeline(action="test", role="filter", runtime="shell", code="...", since_hours=6)
   ```
   检查返回里的 `stats.raw_count`、`stats.output_count`、`stats.size_ratio_pct` 和 `sample`，确认没误杀关键行为、也没漏掉噪音。
3. **保存生效**：
   ```
   phone_pipeline(
     action="save",
     module_id="my.noise_filter",
     role="filter",
     runtime="shell",
     order=150,
     code="...",
     note="过滤系统界面事件",
     since_hours=6
   )
   ```
   `save` 会先试跑一次，只有通过才会写入新版本并生效。保存后 `pipeline_hash` 自动更新，下次流式入库或 `materialize` 会自动重算。
4. **立即重建历史（可选）**：
   ```
   phone_pipeline(action="materialize", view_id="filtered", rebuild=true, since_hours=24)
   ```
5. **启停、调序、回滚与删除**：
   - `phone_pipeline(action="configure", module_id="builtin.default_denoise", enabled=false)`（关闭全部 Filter 后自动回退原始流）
   - `phone_pipeline(action="configure", module_id="my.view", auto_materialize=true)`（开启 Adapter 自动流式落盘）
   - `phone_pipeline(action="history", module_id="my.noise_filter")` 查看版本历史
   - `phone_pipeline(action="configure", module_id="my.noise_filter", version=1)` 回滚到旧版
   - `phone_pipeline(action="show", module_id="my.noise_filter")` 查看当前代码
   - `phone_pipeline(action="remove", module_id="my.noise_filter")` 删除自定义模块

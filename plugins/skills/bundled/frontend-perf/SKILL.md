---
name: frontend-perf
description: 用户问“刚才怎么卡了”、打字或点击延迟、切会话慢、流式停顿、页面报错，或需要对比不同端的性能热点时，用本技能只读查询 Akashic 前端诊断库。
---

# 前端卡顿排查

在内置技能目录 `plugins/skills/bundled/frontend-perf/` 或安装后的本技能目录下运行，脚本只用 Python 标准库。默认打开 `/srv/data/services/akashic/state/workspace/diagnostics/telemetry.sqlite3`。可通过 `AKASHIC_WORKSPACE` 指向 workspace，或用 `--db` 指定完整库路径。

```sh
python3 scripts/query_perf.py window --minutes 5
python3 scripts/query_perf.py window --since 2026-12-30T18:10:00+08:00 --until 2026-12-30T18:12:00+08:00
python3 scripts/query_perf.py op '<op_id>'
python3 scripts/query_perf.py hotspots --days 7
python3 scripts/query_perf.py hotspots --client web-desktop/chrome156 --plugin conversation-ui --limit 10
python3 scripts/query_perf.py --db /tmp/telemetry.sqlite3 health
```

先看时间窗，按用户的设备、时间和动作锁定一条，再按 op_id 还原。时间采用本机时区，耗时单位为毫秒。window 保留错误、失败操作和查询，交互耗时达到 80、强排达到 30、重叠帧达到 150 或 ICP 达到 250 时保留明细。末尾汇总与窗口相交的整批输入桶。op 先列直接关联，再列同页时间重叠的证据（默认 20 条，用 --limit 调整），同期不代表因果。优先报告最慢阶段、实测耗时和支持判断的证据。避免复述可能含隐私的错误正文或栈。

## 怎么读

- 点按先看 input_delay、processing、presentation。输入排队长，向前找阻塞主线程的脚本。处理长，查事件处理器。绘制等待长，核对长帧和 ICP。ICP 还可能包含异步更新，不能和前三项相加。
- forced_style_layout 高，检查写 DOM 后同步读布局。style_layout 是 render 的一部分。script 和 render 也可能重叠。按 page_id 和 frame_id 或 frame_ids 去重，同一帧可能影响多个交互。核对 duration 和 blocking，旧版跨后台的长帧可能包含冻结等待。新版只关联当前可见时段内的整帧。script_source 标记交集最长的脚本，forced_style_layout 汇总相交脚本的估算值，不能全归给这一个入口。script_source 指向 React 调度器时，只能说明回调入口，继续查 script_plugin_id、moduleSha256、sourceCharPosition、slot 和同期业务操作。
- 时间线按快照和终态产生时间显示 turn_stall 与 turn_view，库中 at 仍为回合起点。turn_view 记录相对提交的阶段，旁观回合从首个接收帧起算。跨工具调用沿用同一 turn_id。首字等待看 ack 到 first_thinking_rx、first_answer_rx。max_upstream_gap_ms 只看相邻内容增长，间隔大且没有积压时先查工具耗时、上游和传输。max_backlog_chars 大、max_stall_with_backlog_ms 高，查放字和同期长帧。收帧到 react_commit 长，查调度和组件工作量。next_frame_est 是动画帧回调估计。主线程阻塞也会推迟 WebSocket 回调，单靠间隔不能断言断流。
- turn_stall 是未完成时的快照，每轮最多一次。reason 为 backlog 表示可见态积压停滞达到 2 秒，no_progress 表示可见态等待首字（含工具往返后）30 秒无进展，或已有思考或正文后 15 秒无进展。切走、失败或卸载也可能触发，结合后续同 op_id 的 turn_view 判断。流式慢例只选快照、积压停滞 ≥200 ms 或首个回答到 React 提交 ≥250 ms。整轮时长包含模型和工具耗时。
- request、query 记录失败、超时和耗时 ≥1000 ms 的请求。plugin.activate 记录失败、耗时 ≥100 ms 或 load_ms ≥500 ms 的激活，hotspots 只列激活失败。常规合批间隔 15 秒，队列满或离开页面会提前发送。仅 error、turn_stall 和耗时 ≥250 ms 的 interaction、loaf、chat.* 操作触发 2 秒快发。
- hotspots 在同端、插件、类型与动作内满 30 条才给分位数。query、mount、request 和插件激活与渲染只采慢或失败样本，单独标注。单次 ≥1000 ms、重复 ≥500 ms、失败操作及查询失败或超时单列，每组最多 3 条，默认合计 20 条。--client 和 --plugin 精确筛选，嵌套插件按 nested_plugin_id 归组。快输入按 8 ms 桶合并，不能与慢输入明细直接平均。浏览器 Event Timing 还有最低观测阈值。
- 没查到时先看 health。常规批次最多等 15 秒，严重卡顿或错误约 2 秒快发，服务端另有 1.5 秒缓冲。dropped、send_failed 按页取累计最大值后求和。clock_offset_median_ms 是接收减发送的中位数，含网络延迟。服务端写失败和丢弃数见 GET /api/client/diagnostics 的 server_health。旧页面的交互仍在 diagnostics/client 的 JSONL 里。

## 语音和跟读字幕一起停顿

先对齐录屏、客户端动作和服务端时间。用同页的 `received_ms - sent_wall_ms` 估计时钟差，留出网络延迟。角色继续动、朗读高亮停住时，核对音轨和分段合成耗时。麦克风点击耗时只反映那次交互，`turn_view` 测的是文字回合。两者都不能衡量连续播放。

对于 akashic-m5-balance，可将同一时间窗的合成服务日志通过标准输入交给 `python3 scripts/check_tts.py`。脚本只输出数值。按当前引擎每帧 80 ms、末尾扣除 100 ms 计算音频时长，不计额外尾静音。忽略主动取消和不足 2 秒的短句。任一有效段低于 1 倍实时速度或出现未正常结束的合成时退出码为 1，缺少可判定样本时为 2，通过为 0。应分别检查预热后、长时间空闲后及负载下的连续多句，避免平均值掩盖慢段。

整段达标仍可能有分块延迟。核对 PCM 到达间隔、可播余量和段内 `STARVED`，单独排除主动暂停、段间等待和音源静音。在插件源码仓库可用 `node scripts/webui-performance/verify-voice-playback.mjs /path/to/live2d-companion` 离线验证独立舞台的 Web Audio 排程，按需设置 `CHROMIUM_PATH`。

## 只读钻取

用 `sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)` 读取实际库，保留同目录 WAL。每天按接收时间清理超过 14 天的记录，每天及每写入 2000 行检查性能表和索引占用，超过约 128 MiB 裁旧。空闲页会复用，文件大小可能更大。

- `perf_events` 的 at、sent_wall_ms、received_ms 分别为事件、发送、接收的 Unix 毫秒。client、release、page_id 描述来源。context 是含 host_build、chat_build、catalog_id、epoch 的 JSON。health 每批只在一行保存。
- kind、action、plugin_id、op_id、duration 可直接筛选，payload 是原始事件 JSON。op 的 marks 为相对开始的毫秒。error 的 count 按页和指纹跨批累计，首次详报，之后按 60 秒节流，增量看 delta_count。input_hist 的 first_at、last_at 给出覆盖范围，buckets 下标乘 8 得桶下界，汇总 p50 和 max 取桶下界。
- `usage_events(seq, event_id, received_ms, page_id, client, payload)` 独立记录端内行为，按 event_id 去重，按 seq 增量读取，不计入性能预算。

```sql
SELECT at, client, action, op_id, json_extract(payload, '$.marks') AS stages
FROM perf_events
WHERE kind = 'op' AND action IN ('chat.session.switch', 'chat.session.follow')
ORDER BY at DESC LIMIT 20;
```

切会话分别查看两条操作。新版 `chat.session.switch` 用 `history_ready`、`body_commit`、`body_visible_est` 区分数据可用、提交和布局后可见估计。最后一项来自 IntersectionObserver，实际呈现时间请对照浏览器帧。单独的 `chat.session.follow` 记录 `ws_send` 到匹配请求的 `ws_following`。两条操作可以先后独立结束。统计前台成功样本时分别排除后台、取消、空会话与失败，并按版本分组。

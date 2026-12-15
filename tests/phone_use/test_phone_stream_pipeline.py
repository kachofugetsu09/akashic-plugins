from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
import time
from pathlib import Path


def _load_mods():
    root = Path(__file__).resolve().parents[2] / "plugins" / "phone_use"
    if "phone_use_pipeline_test_pkg" not in sys.modules:
        spec = importlib.util.spec_from_file_location(
            "phone_use_pipeline_test_pkg",
            root / "contract.py",
            submodule_search_locations=[str(root)],
        )
        assert spec is not None and spec.loader is not None
        pkg = importlib.util.module_from_spec(spec)
        sys.modules["phone_use_pipeline_test_pkg"] = pkg
        spec.loader.exec_module(pkg)
        for mod in ("contract", "safety", "bridge", "events", "pipeline", "tools", "server"):
            m_spec = importlib.util.spec_from_file_location(
                f"phone_use_pipeline_test_pkg.{mod}",
                root / f"{mod}.py",
            )
            assert m_spec is not None and m_spec.loader is not None
            m = importlib.util.module_from_spec(m_spec)
            sys.modules[f"phone_use_pipeline_test_pkg.{mod}"] = m
            m_spec.loader.exec_module(m)
    return (
        sys.modules["phone_use_pipeline_test_pkg.bridge"],
        sys.modules["phone_use_pipeline_test_pkg.events"],
        sys.modules["phone_use_pipeline_test_pkg.pipeline"],
        sys.modules["phone_use_pipeline_test_pkg.tools"],
        sys.modules["phone_use_pipeline_test_pkg.server"],
    )


_bridge, _events, _pipeline, _tools, _server = _load_mods()
PhoneBridge = _bridge.PhoneBridge
create_phone_app = _server.create_phone_app
PhoneEventStore = _events.PhoneEventStore
PhoneInformationProvider = _events.PhoneInformationProvider
BUILTIN_DENOISE_ID = _pipeline.BUILTIN_DENOISE_ID
BUILTIN_DIGEST_ID = _pipeline.BUILTIN_DIGEST_ID
BUILTIN_WATCH_SESSIONS_ID = _pipeline.BUILTIN_WATCH_SESSIONS_ID
StreamPipeline = _pipeline.StreamPipeline
PhoneEventsTool = _tools.PhoneEventsTool
PhonePipelineTool = _tools.PhonePipelineTool


def _make_ev(eid: str, ts_ms: int, pkg: str, etype: str, payload: dict[str, object]) -> dict[str, object]:
    return {
        "event_id": eid,
        "ts_ms": ts_ms,
        "adapter": "interaction",
        "event_type": etype,
        "package_name": pkg,
        "payload": payload,
    }


def _seed_store(tmp_path: Path) -> PhoneEventStore:
    store = PhoneEventStore(tmp_path)
    base_ms = int((time.time() - 600) * 1000)
    raw_batch: list[dict[str, object]] = []
    seq = 0

    def add(offset_s: float, et: str, pkg: str, payload: dict[str, object], summary: str = "") -> None:
        nonlocal seq
        seq += 1
        raw_batch.append(
            {
                "event_id": f"ui2:test-run:{seq}",
                "ts_ms": base_ms + int(offset_s * 1000),
                "adapter": "interaction",
                "event_type": et,
                "rule_id": "",
                "package_name": pkg,
                "title": et,
                "summary": summary or et,
                "payload": payload,
            }
        )

    # 1. B 站进度条噪音 state（应被内置降噪滤掉）
    for pct in range(1, 8):
        add(pct, "state", "tv.danmaku.bili", {"control_id": "story_ctrl_seekbar", "state": f"{pct}%"})

    # 2. X 多帧 context（含重复按钮壳子 '转帖'/'喜欢'，应被无监督 DF 自动抠除）
    for idx in range(6):
        add(
            10 + idx * 5,
            "context",
            "com.twitter.android",
            {
                "detail": True,
                "detail_scope": "page",
                "texts": ["转帖", "喜欢", "分享", f"这是第 {idx + 1} 条有价值的推文内容分析"],
            },
        )
    add(40, "scroll", "com.twitter.android", {"dx": 0, "dy": 300})
    add(42, "click", "com.twitter.android", {"control": "喜欢"})  # 壳子点击被过滤
    add(43, "click", "com.twitter.android", {"control": "展开完整讨论线程"})

    # 3. QQ 打字前缀递增合并 + 发送
    add(60, "edit", "com.tencent.mobileqq", {"control_id": "input", "text": "昨天"})
    add(62, "edit", "com.tencent.mobileqq", {"control_id": "input", "text": "昨天让astra"})
    add(64, "edit", "com.tencent.mobileqq", {"control_id": "input", "text": "昨天让astra帮我写了个filter"})
    add(66, "click", "com.tencent.mobileqq", {"control": "发送"})
    add(67, "click", "com.tencent.mobileqq", {"control": "发送"})  # 2s 内重复点击去重

    # 4. 定时操作线索
    add(
        90,
        "click",
        "com.qidian.QDReader",
        {"control": "60分钟", "timer_action": "duration_option", "minutes": 60},
    )

    store.ingest_events("pixel-test", raw_batch)
    return store


def test_builtin_denoise_digest_and_raw_range(tmp_path: Path) -> None:
    store = _seed_store(tmp_path)
    pipeline = StreamPipeline(tmp_path)

    raw = store.query_stream_events(adapter="interaction", since_hours=1.0)
    assert len(raw) == 22

    digest = pipeline.run_view(raw, adapter_id=BUILTIN_DIGEST_ID, window_hours=1.0)
    assert digest["ok"] is True
    assert digest["output_kind"] == "session_digest"
    assert digest["emit_to_watch"] is False

    items = digest["items"]
    assert isinstance(items, list)
    by_app = {item["app"]: item for item in items}

    # B 站只有进度条 state，过滤后不应生成有效会话
    assert "tv.danmaku.bili" not in by_app

    # X 抠掉了 UI 壳子，保留了 6 条真实推文正文
    x_sess = by_app["com.twitter.android"]
    assert "转帖" not in (x_sess.get("novel_texts") or [])
    assert len(x_sess["novel_texts"]) == 6
    assert "展开完整讨论线程" in x_sess["clicks"]
    assert "喜欢" not in x_sess["clicks"]

    # QQ 打字合并成最终句，重复点击去重
    qq_sess = by_app["com.tencent.mobileqq"]
    assert qq_sess["edits"] == ["昨天让astra帮我写了个filter"]
    assert qq_sess["clicks"] == ["发送"]

    # 通过 source_event_ids 精确回查原始流原文
    src_ids = qq_sess["source_event_ids"]
    assert len(src_ids) == 2
    raw_back = store.query_raw_range(start_id=src_ids[0], end_id=src_ids[1], adapter="interaction")
    assert raw_back["count"] >= 3
    texts_back = [e["payload"].get("text") for e in raw_back["events"] if e["event_type"] == "edit"]
    assert "昨天" in texts_back
    assert "昨天让astra帮我写了个filter" in texts_back


def test_watch_events_wide_type_and_gate(tmp_path: Path) -> None:
    store = _seed_store(tmp_path)
    pipeline = StreamPipeline(tmp_path)
    raw = store.query_stream_events(adapter="interaction", since_hours=1.0)

    # 默认 emit_to_watch=False，禁止直接投递
    blocked = asyncio.run(
        pipeline.dispatch_watch_events(
            adapter_id=BUILTIN_WATCH_SESSIONS_ID,
            raw_events=raw,
            watch_emit=None,
            dry_run=False,
        )
    )
    assert blocked["ok"] is False
    assert "emit_to_watch=false" in str(blocked["error"])

    # dry_run 预览可正常运行并返回宽类型 Watch 事件
    preview = asyncio.run(
        pipeline.dispatch_watch_events(
            adapter_id=BUILTIN_WATCH_SESSIONS_ID,
            raw_events=raw,
            watch_emit=None,
            dry_run=True,
        )
    )
    assert preview["ok"] is True
    assert preview["would_emit"] >= 2
    first = preview["items"][0]
    assert first["kind"] == "watch_event"
    assert first["source"] == "phone.behavior"
    assert first["key"].startswith("phone:behavior:")
    assert isinstance(first["data"], dict)
    assert isinstance(first["source_event_ids"], list)

    # 显式开启 emit_to_watch 后投递
    cfg = pipeline.configure_module(BUILTIN_WATCH_SESSIONS_ID, emit_to_watch=True)
    assert cfg["ok"] is True

    emitted: list[dict[str, object]] = []

    async def fake_watch_emit(source: str, **kwargs: object) -> str:
        emitted.append({"source": source, **kwargs})
        return f"w-{len(emitted)}"

    sent = asyncio.run(
        pipeline.dispatch_watch_events(
            adapter_id=BUILTIN_WATCH_SESSIONS_ID,
            raw_events=raw,
            watch_emit=fake_watch_emit,
            dry_run=False,
        )
    )
    assert sent["ok"] is True
    assert sent["emitted"] == len(emitted) >= 2


def test_custom_filter_and_adapter_lifecycle_via_tools(tmp_path: Path) -> None:
    store = _seed_store(tmp_path)
    pipeline = StreamPipeline(tmp_path)
    pipe_tool = PhonePipelineTool(store, pipeline)
    events_tool = PhoneEventsTool(store, pipeline)

    # 1. 自定义 Filter：只保留 QQ 和起点
    filter_code = """
def transform(events, context):
    return [e for e in events if e.get("package_name") in ("com.tencent.mobileqq", "com.qidian.QDReader")]
"""
    res_test = asyncio.run(
        pipe_tool.invoke(
            "k1",
            {"action": "test", "role": "filter", "code": filter_code, "since_hours": 1.0},
        )
    )
    assert res_test.outcome == "success"

    res_save = asyncio.run(
        pipe_tool.invoke(
            "k2",
            {
                "action": "save",
                "module_id": "focus.qq_qidian",
                "role": "filter",
                "code": filter_code,
                "order": 200,
                "note": "仅保留 QQ 与起点",
                "since_hours": 1.0,
            },
        )
    )
    assert res_save.outcome == "success"

    # 2. 自定义 Adapter（自定义 Agent 视图类型 habit_trace）
    adapter_code = """
def adapt(events, context):
    out = []
    for e in events:
        p = e.get("payload") or {}
        if p.get("timer_action") or e.get("event_type") == "edit":
            out.append({
                "kind": "habit_trace",
                "app": e.get("package_name"),
                "signal": e.get("event_type"),
                "value": p.get("text") or p.get("minutes"),
                "source_event_ids": [e.get("id")],
            })
    return out
"""
    res_save_ad = asyncio.run(
        pipe_tool.invoke(
            "k3",
            {
                "action": "save",
                "module_id": "agent.habit_trace",
                "role": "adapter",
                "code": adapter_code,
                "output_kind": "habit_trace",
                "since_hours": 1.0,
            },
        )
    )
    assert res_save_ad.outcome == "success"

    # 3. 通过 phone_events(action="digest", view_adapter="agent.habit_trace") 读取
    res_read = asyncio.run(
        events_tool.invoke(
            "k4",
            {
                "action": "digest",
                "view_adapter": "agent.habit_trace",
                "since_hours": 1.0,
            },
        )
    )
    assert res_read.outcome == "success"
    body = json.loads(res_read.parts[0].value)
    assert body["output_kind"] == "habit_trace"
    assert len(body["items"]) == 2
    assert {i["signal"] for i in body["items"]} == {"edit", "click"}

    # 4. Watch 事件 schema 校验：缺 key 的 watch_event 应拒绝保存
    bad_watch_code = """
def adapt(events, context):
    return [{"source": "phone.test", "title": "no key"}]
"""
    res_bad = asyncio.run(
        pipe_tool.invoke(
            "k5",
            {
                "action": "save",
                "module_id": "watch.bad",
                "role": "adapter",
                "code": bad_watch_code,
                "output_kind": "watch_event",
                "since_hours": 1.0,
            },
        )
    )
    assert res_bad.outcome == "error"

    # 5. UserInformationProvider 也能查 interaction_digest
    provider = PhoneInformationProvider(store, pipeline)
    desc = asyncio.run(provider.describe())
    assert "interaction_digest" in desc["queries"]
    ui_res = asyncio.run(provider.query("interaction_digest", {"since_hours": 1.0}))
    assert ui_res["ok"] is True

    # 6. 内置模块不可删除，但可禁用
    res_rm_builtin = asyncio.run(pipe_tool.invoke("k6", {"action": "remove", "module_id": BUILTIN_DENOISE_ID}))
    assert res_rm_builtin.outcome == "error"
    res_dis_builtin = asyncio.run(
        pipe_tool.invoke("k7", {"action": "configure", "module_id": BUILTIN_DENOISE_ID, "enabled": False})
    )
    assert res_dis_builtin.outcome == "success"


def test_curated_persistence_and_raw_fallback(tmp_path: Path) -> None:
    store = PhoneEventStore(tmp_path)
    pipeline = StreamPipeline(tmp_path)
    events_tool = PhoneEventsTool(store, pipeline)
    pipe_tool = PhonePipelineTool(store, pipeline)

    now_ms = int(time.time() * 1000)

    def _ev(eid: str, ts_ms: int, pkg: str, et: str, payload: dict[str, object]) -> dict[str, object]:
        return {
            "event_id": eid,
            "ts_ms": ts_ms,
            "adapter": "interaction",
            "event_type": et,
            "rule_id": "",
            "package_name": pkg,
            "title": et,
            "summary": et,
            "payload": payload,
        }

    store.ingest_events(
        "pixel-9",
        [
            _ev("ui2:p1", now_ms - 60_000, "com.qidian.QDReader", "state", {"state": "20%"}),
            _ev("ui2:p2", now_ms - 50_000, "com.qidian.QDReader", "click", {"control": "定时关闭", "minutes": 60}),
            _ev("ui2:p3", now_ms - 40_000, "tv.danmaku.bili", "edit", {"control_id": "search", "text": "cs2"}),
            _ev("ui2:p4", now_ms - 39_000, "tv.danmaku.bili", "edit", {"control_id": "search", "text": "cs2 major"}),
            {
                "event_id": "notif:1",
                "ts_ms": now_ms - 35_000,
                "adapter": "notification",
                "event_type": "posted",
                "rule_id": "wechat-notifications",
                "package_name": "com.tencent.mm",
                "title": "群聊",
                "summary": "晚上打球吗",
                "payload": {"text": "晚上打球吗"},
            },
        ],
    )

    # 1. 尚未落库前读 curated -> 自动回退原始流
    r0 = asyncio.run(events_tool.invoke("c0", {"action": "curated", "since_hours": 1.0}))
    assert r0.outcome == "success"
    b0 = json.loads(r0.parts[0].value)
    assert b0["mode"] == "raw_fallback"
    assert b0["fallback_reason"] == "not_materialized"
    assert b0["curated_count"] == 0
    assert b0["raw_fallback_count"] == 4
    assert all(x["origin"] == "raw_fallback" for x in b0["items"])

    # 2. 落库 filtered 视图 + session_digest 视图
    m1 = asyncio.run(pipe_tool.invoke("m1", {"action": "materialize", "view_id": "filtered", "since_hours": 1.0}))
    assert m1.outcome == "success"
    mb1 = json.loads(m1.parts[0].value)
    assert mb1["ok"] is True
    assert mb1["raw_processed"] == 4
    assert mb1["written"] == 2  # state 20% 被滤掉，两条 edit 合并为 1 条
    assert mb1["total_stored"] == 2

    m2 = asyncio.run(
        pipe_tool.invoke("m2", {"action": "materialize", "view_id": BUILTIN_DIGEST_ID, "since_hours": 1.0})
    )
    assert m2.outcome == "success"
    mb2 = json.loads(m2.parts[0].value)
    assert mb2["ok"] is True
    assert mb2["total_stored"] == 2

    r_dig = asyncio.run(events_tool.invoke("c1d", {"action": "curated", "view_id": BUILTIN_DIGEST_ID, "since_hours": 1.0}))
    b_dig = json.loads(r_dig.parts[0].value)
    assert b_dig["mode"] == "curated"
    assert b_dig["curated_count"] == 2
    assert b_dig["items"][0]["package_name"] in ("com.qidian.QDReader", "tv.danmaku.bili")

    # 幂等增量重跑应为 0 新增
    m1_again = asyncio.run(pipe_tool.invoke("m1b", {"action": "materialize", "view_id": "filtered", "since_hours": 1.0}))
    assert json.loads(m1_again.parts[0].value)["raw_processed"] == 0

    # 读取已落库的 curated 视图
    r1 = asyncio.run(events_tool.invoke("c1", {"action": "curated", "view_id": "filtered", "since_hours": 1.0}))
    b1 = json.loads(r1.parts[0].value)
    assert b1["mode"] == "curated"
    assert b1["curated_count"] == 2
    assert b1["raw_fallback_count"] == 0
    assert all(x["origin"] == "curated" for x in b1["items"])

    # 3. 落库后再来新原始事件 -> 混合返回：历史走 curated，新增尾部自动回退 raw_fallback
    store.ingest_events(
        "pixel-9",
        [
            _ev("ui2:p5", now_ms - 5_000, "tv.danmaku.bili", "click", {"control": "播放"}),
        ],
    )
    r2 = asyncio.run(events_tool.invoke("c2", {"action": "curated", "view_id": "filtered", "since_hours": 1.0}))
    b2 = json.loads(r2.parts[0].value)
    assert b2["mode"] == "hybrid"
    assert b2["curated_count"] == 2
    assert b2["raw_fallback_count"] == 1
    assert b2["items"][-1]["origin"] == "raw_fallback"
    assert b2["items"][-1]["event_id"] == "ui2:p5"

    # storage 统计能看到 gap > 0
    st = json.loads(asyncio.run(pipe_tool.invoke("s1", {"action": "storage"})).parts[0].value)
    filtered_stat = next(v for v in st["materialized_views"] if v["view_id"] == "filtered")
    assert filtered_stat["pending_raw_id_gap"] > 0
    assert filtered_stat["up_to_date"] is False

    # 增量同步吸收尾部事件
    m3 = asyncio.run(pipe_tool.invoke("m3", {"action": "materialize", "view_id": "filtered", "since_hours": 1.0}))
    mb3 = json.loads(m3.parts[0].value)
    assert mb3["raw_processed"] == 1
    assert mb3["total_stored"] == 3

    # 4. 非 interaction 适配器未做过滤 -> 直接回退原始 notification event
    r_notif = asyncio.run(
        events_tool.invoke("c3", {"action": "curated", "adapter": "notification", "since_hours": 1.0})
    )
    b_notif = json.loads(r_notif.parts[0].value)
    assert b_notif["mode"] == "raw_fallback"
    assert b_notif["fallback_reason"] == "unfiltered_adapter"
    assert b_notif["raw_fallback_count"] == 1
    assert b_notif["items"][0]["package_name"] == "com.tencent.mm"

    # 5. 禁用所有 Filter -> 自动回退原始流，且 materialize 不重复落库
    pipeline.configure_module(BUILTIN_DENOISE_ID, enabled=False)
    r_nofilter = asyncio.run(events_tool.invoke("c4", {"action": "curated", "view_id": "filtered", "since_hours": 1.0}))
    b_nofilter = json.loads(r_nofilter.parts[0].value)
    assert b_nofilter["mode"] == "raw_fallback"
    assert b_nofilter["fallback_reason"] == "no_active_filters"
    assert b_nofilter["raw_fallback_count"] == 5

    m_pass = asyncio.run(pipe_tool.invoke("m4", {"action": "materialize", "view_id": "filtered", "since_hours": 1.0}))
    mb_pass = json.loads(m_pass.parts[0].value)
    assert mb_pass["mode"] == "raw_passthrough"

    # 6. PhoneInformationProvider 也能直接读 curated_events
    provider = PhoneInformationProvider(store, pipeline)
    desc = asyncio.run(provider.describe())
    assert "curated_events" in desc["queries"]
    ui_cur = asyncio.run(provider.query("curated_events", {"view_id": "filtered", "since_hours": 1.0}))
    assert ui_cur["ok"] is True
    assert ui_cur["mode"] == "raw_fallback"


def test_shell_runtime_filter_and_adapter_and_rollback(tmp_path: Path):
    store = PhoneEventStore(tmp_path)
    pipeline = StreamPipeline(tmp_path)
    pipe_tool = PhonePipelineTool(store, pipeline)
    now_ms = int(time.time() * 1000)

    store.ingest_events(
        "pixel-9",
        [
            _make_ev("ui2:s1", now_ms - 30_000, "com.android.systemui", "click", {"control": "状态栏"}),
            _make_ev("ui2:s2", now_ms - 20_000, "com.qidian.QDReader", "click", {"control": "定时关闭"}),
            _make_ev("ui2:s3", now_ms - 10_000, "tv.danmaku.bili", "click", {"control": "播放"}),
        ],
    )

    # 1. Shell Filter：前面输出调试日志，最后一行输出 {status, items}，并校验环境变量
    shell_filter = r'''
echo "debug: role=$PHONE_PIPELINE_ROLE db=$PHONE_EVENTS_DB"
python3 - <<'PY'
import json, os, pathlib
assert os.environ["PHONE_PIPELINE_ROLE"] == "filter"
assert pathlib.Path(os.environ["PHONE_EVENTS_DB"]).is_file()
data = json.load(open(os.environ["PHONE_EVENTS_INPUT"], encoding="utf-8"))
kept = [e for e in data["events"] if e.get("package_name") != "com.android.systemui"]
print(json.dumps({"status": "ok", "items": kept, "note": "dropped systemui"}, ensure_ascii=False))
PY
'''
    t_res = asyncio.run(
        pipe_tool.invoke(
            "sh-t1",
            {"action": "test", "role": "filter", "runtime": "shell", "code": shell_filter, "since_hours": 1.0},
        )
    )
    assert t_res.outcome == "success"
    tb = json.loads(t_res.parts[0].value)
    assert tb["ok"] is True
    assert tb["runtime"] == "shell"
    assert tb["stats"]["output_count"] == 2

    # 2. 保存 v1 (python) -> 升级 v2 (shell) -> 回滚到 v1
    py_v1 = "def transform(events, context):\n    return events\n"
    s1 = asyncio.run(
        pipe_tool.invoke(
            "sh-s1",
            {
                "action": "save",
                "module_id": "custom.drop_sysui",
                "role": "filter",
                "runtime": "python",
                "order": 150,
                "code": py_v1,
                "note": "v1 python",
                "since_hours": 1.0,
            },
        )
    )
    assert s1.outcome == "success"

    s2 = asyncio.run(
        pipe_tool.invoke(
            "sh-s2",
            {
                "action": "save",
                "module_id": "custom.drop_sysui",
                "role": "filter",
                "runtime": "shell",
                "order": 150,
                "code": shell_filter,
                "note": "v2 shell",
                "since_hours": 1.0,
            },
        )
    )
    assert s2.outcome == "success"
    s2b = json.loads(s2.parts[0].value)
    assert s2b["saved"]["version"] == 2
    assert s2b["saved"]["runtime"] == "shell"

    # 运行过滤链生效（systemui 被剔除）
    raw = store.query_stream_events(adapter="interaction", since_hours=1.0)
    filtered, ctx, _ = pipeline.run_filters(raw)
    assert Path(ctx["db_path"]).is_file()
    assert all(e["package_name"] != "com.android.systemui" for e in filtered)

    # 回滚到 v1 自动切回 python runtime
    rb = asyncio.run(
        pipe_tool.invoke("sh-rb", {"action": "configure", "module_id": "custom.drop_sysui", "version": 1})
    )
    assert rb.outcome == "success"
    assert json.loads(rb.parts[0].value)["module"]["runtime"] == "python"

    # 3. Shell Adapter：status=empty 与 status=error 契约
    empty_sh = 'echo "nothing"; echo \'{"status":"empty","items":[]}\''
    t_empty = asyncio.run(
        pipe_tool.invoke(
            "sh-empty",
            {"action": "test", "role": "adapter", "runtime": "shell", "code": empty_sh, "since_hours": 1.0},
        )
    )
    assert t_empty.outcome == "success"
    assert json.loads(t_empty.parts[0].value)["stats"]["output_count"] == 0

    err_sh = 'echo \'{"status":"error","note":"boom"}\''
    t_err = asyncio.run(
        pipe_tool.invoke(
            "sh-err",
            {"action": "test", "role": "adapter", "runtime": "shell", "code": err_sh, "since_hours": 1.0},
        )
    )
    assert t_err.outcome == "error"
    assert "boom" in json.loads(t_err.parts[0].value)["error"]


def test_streaming_ingest_writes_raw_append_only_and_filters_to_curated(tmp_path: Path):
    from fastapi.testclient import TestClient

    bridge = PhoneBridge()
    store = PhoneEventStore(tmp_path)
    pipeline = StreamPipeline(tmp_path)

    # 开启 builtin.session_digest 的自动流式落盘
    pipeline.configure_module(BUILTIN_DIGEST_ID, auto_materialize=True)

    watch_received: list[str] = []
    stream_triggers: list[int] = []

    async def on_events_ingested(evs):
        watch_received.extend(e.event_id for e in evs)

    async def on_interactions_ingested(evs):
        stream_triggers.append(len(evs))
        pipeline.materialize_streaming(store, lookback_hours=1.0)

    app = create_phone_app(
        bridge,
        event_store=store,
        on_events_ingested=on_events_ingested,
        on_interactions_ingested=on_interactions_ingested,
    )
    client = TestClient(app)
    now_ms = int(time.time() * 1000)

    resp = client.post(
        "/api/phone/events",
        json={
            "device_id": "pixel-9",
            "events": [
                _make_ev("ui2:st1", now_ms - 20_000, "com.qidian.QDReader", "state", {"state": "50%"}),
                _make_ev("ui2:st2", now_ms - 10_000, "com.qidian.QDReader", "click", {"control": "听书"}),
            ],
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["accepted"] == 2
    assert watch_received == []  # 交互流绝不自动进 Watch
    assert stream_triggers == [2]

    # 原始库 append-only 保留全部 2 条
    raw = store.query_stream_events(adapter="interaction", since_hours=1.0)
    assert len(raw) == 2

    # 过滤库已自动流式落盘（filtered 仅剩 1 条 click，session_digest 也已自动落盘）
    cur = pipeline.read_curated(store, view_id="filtered", since_hours=1.0)
    assert cur["mode"] == "curated"
    assert cur["curated_count"] == 1
    assert cur["items"][0]["event_type"] == "click"

    cur_dig = pipeline.read_curated(store, view_id=BUILTIN_DIGEST_ID, since_hours=1.0)
    assert cur_dig["mode"] == "curated"
    assert cur_dig["curated_count"] == 1


def test_phone_stream_skill_exists():
    skill_path = Path(__file__).resolve().parents[2] / "plugins" / "phone_use" / "skills" / "phone-stream" / "SKILL.md"
    assert skill_path.is_file()
    text = skill_path.read_text(encoding="utf-8")
    assert "name: phone-stream" in text
    assert "PHONE_EVENTS_INPUT" in text
    assert "curated_events" in text


def test_scoped_materialize_rejected_and_device_isolation(tmp_path: Path):
    """局部 materialize 不得污染全局水位线；全量落盘后多设备在 filtered 与 session_digest 中严格隔离。"""
    store = PhoneEventStore(tmp_path / "events.sqlite3")
    pipeline = StreamPipeline(tmp_path)
    now_ms = int(time.time() * 1000)

    store.ingest_events(
        "dev-a",
        [_make_ev("ui2:a1", now_ms - 30_000, "com.qidian.QDReader", "click", {"control": "设备A点击"})],
    )
    store.ingest_events(
        "dev-b",
        [_make_ev("ui2:b1", now_ms - 20_000, "com.qidian.QDReader", "click", {"control": "设备B点击"})],
    )

    # 局部 device_id materialize 应直接拒绝，不推进全局水位线
    bad = pipeline.materialize(store, view_id="filtered", since_hours=1.0, device_id="dev-b")
    assert bad["ok"] is False
    assert store.get_pipeline_watermark("filtered") is None

    # 全量落盘后按 device_id 查询严格隔离
    ok_f = pipeline.materialize(store, view_id="filtered", since_hours=1.0)
    assert ok_f["ok"] is True
    read_a = pipeline.read_curated(store, view_id="filtered", device_id="dev-a", since_hours=1.0)
    read_b = pipeline.read_curated(store, view_id="filtered", device_id="dev-b", since_hours=1.0)
    assert [x["device_id"] for x in read_a["items"]] == ["dev-a"]
    assert [x["device_id"] for x in read_b["items"]] == ["dev-b"]

    # session_digest 也按 device_id 隔离，不发生跨设备摘要泄漏
    ok_d = pipeline.materialize(store, view_id=BUILTIN_DIGEST_ID, since_hours=1.0)
    assert ok_d["ok"] is True
    dig_a = pipeline.read_curated(store, view_id=BUILTIN_DIGEST_ID, device_id="dev-a", since_hours=1.0)
    dig_b = pipeline.read_curated(store, view_id=BUILTIN_DIGEST_ID, device_id="dev-b", since_hours=1.0)
    assert len(dig_a["items"]) == 1
    assert dig_a["items"][0]["device_id"] == "dev-a"
    assert dig_a["items"][0]["payload"]["clicks"] == ["设备A点击"]
    assert len(dig_b["items"]) == 1
    assert dig_b["items"][0]["device_id"] == "dev-b"
    assert dig_b["items"][0]["payload"]["clicks"] == ["设备B点击"]


def test_out_of_order_batch_pagination_never_skips_events(tmp_path: Path):
    """离线乱序补传且超过单批大小时，按 id ASC 循环分页不得跳过任何事件。"""
    store = PhoneEventStore(tmp_path / "events.sqlite3")
    pipeline = StreamPipeline(tmp_path)
    pipeline.materialize_batch_size = 3
    now_ms = int(time.time() * 1000)

    # 刻意让后入库（大 id）的事件带有更早的 ts_ms，模拟离线补传乱序
    events = [
        _make_ev("ui2:oo1", now_ms - 10_000, "com.app.one", "click", {"control": "c1"}),
        _make_ev("ui2:oo2", now_ms - 50_000, "com.app.one", "click", {"control": "c2"}),
        _make_ev("ui2:oo3", now_ms - 20_000, "com.app.one", "click", {"control": "c3"}),
        _make_ev("ui2:oo4", now_ms - 60_000, "com.app.one", "click", {"control": "c4"}),
        _make_ev("ui2:oo5", now_ms - 5_000, "com.app.one", "click", {"control": "c5"}),
    ]
    store.ingest_events("pixel-9", events)

    res = pipeline.materialize(store, view_id="filtered", since_hours=1.0)
    assert res["ok"] is True
    assert res["batches"] == 2
    assert res["raw_processed"] == 5
    assert res["written"] == 5

    cur = pipeline.read_curated(store, view_id="filtered", since_hours=1.0, limit=20)
    assert cur["mode"] == "curated"
    assert cur["curated_count"] == 5
    ctrls = {item["payload"]["payload"]["control"] for item in cur["items"]}
    assert ctrls == {"c1", "c2", "c3", "c4", "c5"}


def test_filter_error_aborts_materialize_without_advancing_watermark(tmp_path: Path):
    """Filter 执行失败时必须中止落盘，不写入 curated_events 也不推进水位线。"""
    store = PhoneEventStore(tmp_path / "events.sqlite3")
    pipeline = StreamPipeline(tmp_path)
    now_ms = int(time.time() * 1000)
    store.ingest_events(
        "pixel-9",
        [_make_ev("ui2:fe1", now_ms - 10_000, "com.app.one", "click", {"control": "ok"})],
    )

    # 先保存一个正常过滤模块，再篡改其源码模拟运行时异常
    raw = store.query_stream_events(adapter="interaction", since_hours=1.0)
    saved = pipeline.save_module(
        module_id="flaky_filter",
        role="filter",
        code="def transform(events, context):\n    return list(events)\n",
        raw_events=raw,
    )
    assert saved["ok"] is True
    # 直接往模块文件写入必然抛错的源码
    mod_file = pipeline._module_file("flaky_filter", 1)
    mod_file.write_text("def transform(events, context):\n    raise RuntimeError('boom')\n", encoding="utf-8")

    mat = pipeline.materialize(store, view_id="filtered", since_hours=1.0)
    assert mat["ok"] is False
    assert "中止落盘" in str(mat.get("error"))
    assert store.get_pipeline_watermark("filtered") is None


def test_raw_fallback_returns_newest_events_beyond_limit(tmp_path: Path):
    """raw_fallback 场景下超过 limit（如 250 条读 limit=5）必须返回最新的 5 条而非最老的 5 条。"""
    store = PhoneEventStore(tmp_path / "events.sqlite3")
    pipeline = StreamPipeline(tmp_path)
    now_ms = int(time.time() * 1000)

    batch = [
        _make_ev(f"ui2:n{i:03d}", now_ms - (250 - i) * 1000, "com.app.seq", "click", {"control": f"item-{i:03d}"})
        for i in range(250)
    ]
    store.ingest_events("pixel-9", batch)

    # 未落盘触发 raw_fallback
    res = pipeline.read_curated(store, view_id="filtered", since_hours=1.0, limit=5)
    assert res["mode"] == "raw_fallback"
    ctrls = [item["payload"]["control"] for item in res["items"]]
    assert ctrls == ["item-245", "item-246", "item-247", "item-248", "item-249"]

    # 停用全部 filter 触发 no_active_filters 回退同样返回最新 5 条
    pipeline.configure_module(BUILTIN_DENOISE_ID, enabled=False)
    res2 = pipeline.read_curated(store, view_id="filtered", since_hours=1.0, limit=5)
    assert res2["fallback_reason"] == "no_active_filters"
    ctrls2 = [item["payload"]["control"] for item in res2["items"]]
    assert ctrls2 == ["item-245", "item-246", "item-247", "item-248", "item-249"]


def test_disabled_watch_adapter_blocked_from_dispatch(tmp_path: Path):
    """禁用的 Watch Adapter 不得投递给 Watch。"""
    store = PhoneEventStore(tmp_path / "events.sqlite3")
    pipeline = StreamPipeline(tmp_path)
    now_ms = int(time.time() * 1000)
    store.ingest_events(
        "pixel-9",
        [_make_ev("ui2:w1", now_ms - 10_000, "com.qidian.QDReader", "click", {"control": "听书"})],
    )
    raw = store.query_stream_events(adapter="interaction", since_hours=1.0)

    pipeline.configure_module(BUILTIN_WATCH_SESSIONS_ID, enabled=False, emit_to_watch=True)

    async def fake_emit(*args, **kwargs):
        return "ev_1"

    res = asyncio.run(
        pipeline.dispatch_watch_events(
            adapter_id=BUILTIN_WATCH_SESSIONS_ID,
            raw_events=raw,
            watch_emit=fake_emit,
            dry_run=False,
        )
    )
    assert res["ok"] is False
    assert "已禁用" in str(res.get("error"))


def test_digest_newest_first_coverage_and_before_ts_pagination(tmp_path: Path) -> None:
    """超过 max_events 时必须优先保留最新窗口、如实返回 coverage，并支持 before_ts_ms 向前翻页。"""
    store = PhoneEventStore(tmp_path / "events.sqlite3")
    pipeline = StreamPipeline(tmp_path)
    events_tool = PhoneEventsTool(store, pipeline)
    now_ms = int(time.time() * 1000)

    # 跨 20 小时写入 300 条交互事件（每 4 分钟 1 条），索引 299 最新
    batch = [
        _make_ev(
            f"ui2:w{i:03d}",
            now_ms - (299 - i) * 240_000,
            f"com.app.p{i % 5}",
            "click",
            {"control": f"btn-{i:03d}"},
        )
        for i in range(300)
    ]
    store.ingest_events("pixel-9", batch)

    # 1. query_stream_window(max_events=100) 返回最新 100 条（200..299）且时间升序
    items1, cov1 = store.query_stream_window(adapter="interaction", since_hours=24.0, max_events=100)
    assert len(items1) == 100
    assert items1[0]["event_id"] == "ui2:w200"
    assert items1[-1]["event_id"] == "ui2:w299"
    assert cov1["raw_truncated"] is True
    assert cov1["raw_limit"] == 100
    assert cov1["next_before_ts_ms"] == items1[0]["ts_ms"] - 1

    # 2. 用 next_before_ts_ms 向前翻页得到 100..199，不重不漏
    items2, cov2 = store.query_stream_window(
        adapter="interaction",
        since_hours=24.0,
        until_ms=int(cov1["next_before_ts_ms"]),
        max_events=100,
    )
    assert len(items2) == 100
    assert items2[0]["event_id"] == "ui2:w100"
    assert items2[-1]["event_id"] == "ui2:w199"
    assert cov2["raw_truncated"] is True

    # 3. PhoneEventsTool(action="digest") 透传 coverage 与截断提示
    res = asyncio.run(
        events_tool.invoke("d1", {"action": "digest", "since_hours": 24.0, "max_events": 100})
    )
    assert res.outcome == "success"
    body = json.loads(res.parts[0].value)
    assert body["coverage"]["raw_truncated"] is True
    assert body["coverage"]["next_before_ts_ms"] == items1[0]["ts_ms"] - 1
    assert "note" in body and "before_ts_ms" in body["note"]


def test_userinformation_interaction_digest_trims_under_size_budget(tmp_path: Path) -> None:
    """UserInformation interaction_digest 超出 96 KiB 时自动保最新切片并标注截断，不触发 too_large。"""
    store = PhoneEventStore(tmp_path / "events.sqlite3")
    pipeline = StreamPipeline(tmp_path)
    provider = PhoneInformationProvider(store, pipeline)
    now_ms = int(time.time() * 1000)

    # 构造 400 个独立短会话（每隔 60s 切不同包名），每个带较长文本使总 JSON 远超 96 KiB
    batch = [
        _make_ev(
            f"ui2:big{i:03d}",
            now_ms - (399 - i) * 60_000,
            f"com.big.app{i:03d}",
            "click",
            {"control": f"latest-session-{i:03d}-" + ("x" * 240)},
        )
        for i in range(400)
    ]
    store.ingest_events("pixel-9", batch)

    res = asyncio.run(provider.query("interaction_digest", {"since_hours": 24.0}))
    assert res["ok"] is True
    encoded = json.dumps(res, ensure_ascii=False).encode("utf-8")
    assert len(encoded) <= 96_000
    cov = res["coverage"]
    assert cov["items_truncated"] is True
    assert cov["items_dropped"] > 0
    assert isinstance(cov["next_before_ts_ms"], int)
    # 必须保留最新会话，而不是最旧会话
    assert res["items"][-1]["app"] == "com.big.app399"


def test_same_ms_composite_cursor_pagination_and_oversized_single_item(tmp_path: Path) -> None:
    """同毫秒边界翻页用 (before_ts_ms, before_id) 复合游标不漏行；单条摘要超字节上限时 0 条兜底不突破上限。"""
    store = PhoneEventStore(tmp_path / "events.sqlite3")
    pipeline = StreamPipeline(tmp_path)
    events_tool = PhoneEventsTool(store, pipeline)
    provider = PhoneInformationProvider(store, pipeline)
    now_ms = int(time.time() * 1000)

    # 1. 写入 5 条同毫秒事件（ts_ms 全部相同，靠自增 id 区分顺序）
    same_ts = now_ms - 5_000
    batch = [
        _make_ev(f"ui2:same{i}", same_ts, "com.app.same", "click", {"control": f"c{i}"})
        for i in range(5)
    ]
    store.ingest_events("pixel-9", batch)

    page1, cov1 = store.query_stream_window(adapter="interaction", since_hours=1.0, max_events=2)
    assert [e["event_id"] for e in page1] == ["ui2:same3", "ui2:same4"]
    assert cov1["raw_truncated"] is True
    assert cov1["next_before_ts_ms"] == same_ts
    assert cov1["next_before_id"] == page1[0]["id"]

    page2, cov2 = store.query_stream_window(
        adapter="interaction",
        since_hours=1.0,
        until_ms=int(cov1["next_before_ts_ms"]),
        before_id=int(cov1["next_before_id"]),
        max_events=2,
    )
    assert [e["event_id"] for e in page2] == ["ui2:same1", "ui2:same2"]
    assert cov2["raw_truncated"] is True
    assert cov2["next_before_ts_ms"] == same_ts
    assert cov2["next_before_id"] == page2[0]["id"]

    page3, cov3 = store.query_stream_window(
        adapter="interaction",
        since_hours=1.0,
        until_ms=int(cov2["next_before_ts_ms"]),
        before_id=int(cov2["next_before_id"]),
        max_events=2,
    )
    assert [e["event_id"] for e in page3] == ["ui2:same0"]
    assert cov3["raw_truncated"] is False
    assert cov3["next_before_ts_ms"] is None
    assert cov3["next_before_id"] is None

    # 工具与 UserInformation provider 均接受 before_id
    res_tool = asyncio.run(
        events_tool.invoke(
            "d2",
            {
                "action": "digest",
                "since_hours": 1.0,
                "max_events": 2,
                "before_ts_ms": cov1["next_before_ts_ms"],
                "before_id": cov1["next_before_id"],
            },
        )
    )
    assert res_tool.outcome == "success"
    body_tool = json.loads(res_tool.parts[0].value)
    assert body_tool["coverage"]["next_before_id"] == page2[0]["id"]

    res_prov = asyncio.run(
        provider.query(
            "interaction_digest",
            {
                "since_hours": 1.0,
                "before_ts_ms": cov1["next_before_ts_ms"],
                "before_id": cov1["next_before_id"],
            },
        )
    )
    assert res_prov["ok"] is True

    # 2. 单条摘要就远超 max_output_bytes 时，0 条兜底保证总字节数不超硬上限
    huge_raw = [
        {
            "id": 900 + i,
            "event_id": f"ui2:huge{i}",
            "ts_ms": now_ms - (30 - i) * 1000,
            "ts_iso": f"2026-12-15T12:00:{i:02d}+08:00",
            "adapter": "interaction",
            "event_type": "click",
            "package_name": "com.huge.editor",
            "title": "editor",
            "summary": "s",
            "payload": {"control": f"unique-button-{i:02d}-" + ("Z" * 160)},
        }
        for i in range(25)
    ]
    unbounded = pipeline.run_view(huge_raw, adapter_id="builtin.session_digest", max_output_bytes=None)
    assert len(unbounded["items"]) == 1
    out = pipeline.run_view(huge_raw, adapter_id="builtin.session_digest", max_output_bytes=900)
    assert out["ok"] is True
    assert out["items"] == []
    assert out["coverage"]["items_truncated"] is True
    assert out["coverage"]["items_dropped"] == 1
    assert len(json.dumps(out, ensure_ascii=False).encode("utf-8")) <= 900


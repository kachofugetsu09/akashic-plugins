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
        for mod in ("contract", "safety", "bridge", "events", "pipeline", "tools"):
            m_spec = importlib.util.spec_from_file_location(
                f"phone_use_pipeline_test_pkg.{mod}",
                root / f"{mod}.py",
            )
            assert m_spec is not None and m_spec.loader is not None
            m = importlib.util.module_from_spec(m_spec)
            sys.modules[f"phone_use_pipeline_test_pkg.{mod}"] = m
            m_spec.loader.exec_module(m)
    return (
        sys.modules["phone_use_pipeline_test_pkg.events"],
        sys.modules["phone_use_pipeline_test_pkg.pipeline"],
        sys.modules["phone_use_pipeline_test_pkg.tools"],
    )


_events, _pipeline, _tools = _load_mods()
PhoneEventStore = _events.PhoneEventStore
PhoneInformationProvider = _events.PhoneInformationProvider
BUILTIN_DENOISE_ID = _pipeline.BUILTIN_DENOISE_ID
BUILTIN_DIGEST_ID = _pipeline.BUILTIN_DIGEST_ID
BUILTIN_WATCH_SESSIONS_ID = _pipeline.BUILTIN_WATCH_SESSIONS_ID
StreamPipeline = _pipeline.StreamPipeline
PhoneEventsTool = _tools.PhoneEventsTool
PhonePipelineTool = _tools.PhonePipelineTool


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

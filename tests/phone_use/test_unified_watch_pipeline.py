from __future__ import annotations

from contextlib import asynccontextmanager
import asyncio
import json
import time
from pathlib import Path
from typing import Any, cast

import httpx
import pytest

import plugins.phone_use.plugin as phone_plugin_mod
from plugins.phone_use.events import (
    PhoneEventStore,
    PhoneInformationProvider,
    PhoneSubscriptionRule,
    RuleActionsConfig,
)
from plugins.phone_use.pipeline import (
    BUILTIN_DENOISE_ID,
    BUILTIN_DIGEST_ID,
    BUILTIN_WATCH_SESSIONS_ID,
    StreamPipeline,
)
from plugins.phone_use.server import create_phone_app
from plugins.phone_use.tools import PhoneEventsTool, PhonePipelineTool

NOTIF_MEDIA_ADAPTER = """
def adapt(events, context):
    out = []
    for e in events:
        if e["adapter"] == "notification":
            if "领券" in (e.get("summary") or ""):
                continue
            out.append({
                "source": "phone.notif_filtered",
                "title": e.get("title") or e.get("package_name") or "通知",
                "text": e.get("summary") or "",
                "at": e.get("ts_iso") or "",
                "state": False,
                "key": f"phone:{e['device_id']}:{e['event_id']}",
                "source_event_ids": [e["id"]],
            })
        elif e["adapter"] == "media":
            out.append({
                "source": "phone.media_filtered",
                "title": e.get("title") or "媒体",
                "text": e.get("summary") or "",
                "at": e.get("ts_iso") or "",
                "state": True,
                "key": f"phone:{e['device_id']}:{e['event_id']}",
                "source_event_ids": [e["id"]],
            })
    return out
"""

CROSS_ADAPTER = """
def adapt(events, context):
    return [
        {
            "source": "phone.cross",
            "title": f"{e['adapter']}:{e['event_type']}",
            "text": e.get("summary") or e.get("title") or "ok",
            "at": e.get("ts_iso") or "",
            "state": False,
            "key": f"cross:{e['id']}",
            "source_event_ids": [e["id"]],
        }
        for e in events
    ]
"""

SHARED_KEY_MULTI_SOURCE_ADAPTER = """
def adapt(events, context):
    out = []
    for e in events:
        src = "phone.a" if e["adapter"] == "notification" else "phone.b"
        out.append({
            "source": src,
            "title": e.get("title") or src,
            "text": e.get("summary") or "ok",
            "at": e.get("ts_iso") or "",
            "state": False,
            "key": "shared-key",
            "source_event_ids": [e["id"]],
        })
    return out
"""


def _ev(
    seq: int,
    ts: int,
    *,
    adapter: str = "notification",
    event_type: str = "notification_posted",
    pkg: str = "com.eg.android.AlipayGphone",
    title: str = "交易提醒",
    summary: str = "支出 12.00 元",
    rule_id: str = "alipay-notifications",
    payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "event_id": f"{adapter}-{seq}",
        "adapter": adapter,
        "event_type": event_type,
        "rule_id": rule_id,
        "package_name": pkg,
        "title": title,
        "summary": summary,
        "ts_ms": ts,
        "payload": payload or {},
    }


@pytest.mark.asyncio
async def test_multi_adapter_replay_save_preview_and_raw_range(tmp_path: Path) -> None:
    store = PhoneEventStore(tmp_path)
    pipe = StreamPipeline(tmp_path)
    p_tool = PhonePipelineTool(store, pipe)
    e_tool = PhoneEventsTool(store, pipe)
    provider = PhoneInformationProvider(store, pipe)

    now = int(time.time() * 1000) - 5000
    store.ingest_events(
        "pixel",
        [
            _ev(1, now, adapter="notification", title="交易提醒", summary="支出 12.00 元"),
            _ev(2, now + 100, adapter="notification", title="乘车码", summary="领券坐地铁最高省10元"),
            _ev(
                3,
                now + 200,
                adapter="media",
                event_type="media_playing",
                pkg="com.qidian.QDReader",
                title="起点读书 [playing] 第1章",
                summary="起点",
                rule_id="media-playback",
            ),
            _ev(
                4,
                now + 300,
                adapter="interaction",
                event_type="click",
                pkg="com.qidian.QDReader",
                title="",
                summary="click",
                rule_id="",
            ),
        ],
    )

    # 1. 多类型 test 回放，自动跳过 interaction 仅消费 notification + media
    res_test = await p_tool.invoke(
        "k1",
        {
            "action": "test",
            "role": "adapter",
            "output_kind": "watch_event",
            "input_adapters": ["notification", "media"],
            "code": NOTIF_MEDIA_ADAPTER,
            "start_ms": now,
            "end_ms": now + 1000,
        },
    )
    data_test = json.loads(str(res_test.parts[0].value))
    assert data_test["ok"], data_test
    assert data_test["input_adapters"] == ["notification", "media"]
    assert data_test["stats"]["raw_count"] == 3
    assert data_test["stats"]["output_count"] == 2
    assert [item["source"] for item in data_test["sample"]] == ["phone.notif_filtered", "phone.media_filtered"]

    # 2. 保存并检查元数据 + 更新代码时省略可选字段自动保留，显式 auto_materialize=False 生效 (M3)
    res_save = await p_tool.invoke(
        "k2",
        {
            "action": "save",
            "module_id": "custom.watch_device",
            "role": "adapter",
            "output_kind": "watch_event",
            "order": 120,
            "raw_input": True,
            "auto_materialize": True,
            "emit_to_watch": True,
            "watch_source": "phone.device_mix",
            "input_adapters": ["notification", "media"],
            "code": NOTIF_MEDIA_ADAPTER,
            "start_ms": now,
            "end_ms": now + 1000,
        },
    )
    data_save = json.loads(str(res_save.parts[0].value))
    assert data_save["ok"], data_save
    assert data_save["saved"]["input_adapters"] == ["notification", "media"]

    res_save2 = await p_tool.invoke(
        "k3",
        {
            "action": "save",
            "module_id": "custom.watch_device",
            "role": "adapter",
            "auto_materialize": False,
            "code": NOTIF_MEDIA_ADAPTER + "\n# v2\n",
            "start_ms": now,
            "end_ms": now + 1000,
        },
    )
    data_save2 = json.loads(str(res_save2.parts[0].value))
    assert data_save2["ok"], data_save2
    saved2 = data_save2["saved"]
    assert saved2["version"] == 2
    assert saved2["input_adapters"] == ["notification", "media"]
    assert saved2["output_kind"] == "watch_event"
    assert saved2["order"] == 120
    assert saved2["raw_input"] is True
    assert saved2["emit_to_watch"] is True
    assert saved2["watch_source"] == "phone.device_mix"
    assert saved2["auto_materialize"] is False
    assert data_save2["test_report"]["stats"]["raw_count"] == 3

    # 3. dispatch_watch dry_run 自动使用模块订阅，但传入冲突 input_adapters 必须拒绝 (M1)
    res_dry_bad = await p_tool.invoke(
        "k4a",
        {
            "action": "dispatch_watch",
            "module_id": "custom.watch_device",
            "input_adapters": ["media"],
            "dry_run": True,
            "start_ms": now,
            "end_ms": now + 1000,
        },
    )
    data_dry_bad = json.loads(str(res_dry_bad.parts[0].value))
    assert data_dry_bad["ok"] is False

    res_dry = await p_tool.invoke(
        "k4",
        {
            "action": "dispatch_watch",
            "module_id": "custom.watch_device",
            "dry_run": True,
            "start_ms": now,
            "end_ms": now + 1000,
        },
    )
    data_dry = json.loads(str(res_dry.parts[0].value))
    assert data_dry["ok"], data_dry
    assert data_dry["would_emit"] == 2

    # 4. phone_events(watch_events) 与 PhoneInformationProvider 自动按订阅预览，未订阅 adapter 报错 (M1)
    res_preview = await e_tool.invoke(
        "k5",
        {"action": "watch_events", "view_adapter": "custom.watch_device", "since_hours": 1.0},
    )
    data_preview = json.loads(str(res_preview.parts[0].value))
    assert data_preview["ok"], data_preview
    assert len(data_preview["items"]) == 2
    src_ids = data_preview["items"][0]["source_event_ids"] + data_preview["items"][1]["source_event_ids"]

    res_bad_preview = await e_tool.invoke(
        "k5b",
        {"action": "watch_events", "view_adapter": "custom.watch_device", "adapter": "foreground", "since_hours": 1.0},
    )
    assert json.loads(str(res_bad_preview.parts[0].value))["ok"] is False

    ui_view = await provider.query("interaction_digest", {"view_adapter": "custom.watch_device", "since_hours": 1.0})
    assert ui_view["ok"] is True
    assert len(cast(list[Any], ui_view["items"])) == 2

    # 5. raw_range: 显式 event_ids 跨源且含 rule_id；空列表返回空；start_id/end_id 默认维持 interaction (M8/L4)
    res_raw = await e_tool.invoke("k6", {"action": "raw_range", "event_ids": src_ids})
    data_raw = json.loads(str(res_raw.parts[0].value))
    assert data_raw["count"] == 2
    assert {e["adapter"] for e in data_raw["events"]} == {"notification", "media"}
    assert {e["rule_id"] for e in data_raw["events"]} == {"alipay-notifications", "media-playback"}

    res_empty = await e_tool.invoke("k6b", {"action": "raw_range", "event_ids": []})
    assert json.loads(str(res_empty.parts[0].value))["count"] == 0

    res_range = await e_tool.invoke("k6c", {"action": "raw_range", "start_id": 1, "end_id": 4})
    data_range = json.loads(str(res_range.parts[0].value))
    assert data_range["count"] == 1
    assert data_range["events"][0]["adapter"] == "interaction"

    # 6. test(role="filter", module_id=已有adapter) 必须提前拒绝角色冲突，不喂给 transform (M1)
    res_conflict = await p_tool.invoke(
        "k7",
        {
            "action": "test",
            "module_id": "custom.watch_device",
            "role": "filter",
            "code": "def transform(e, c): return e",
        },
    )
    assert json.loads(str(res_conflict.parts[0].value))["ok"] is False


@pytest.mark.asyncio
async def test_h1_online_input_change_guard_and_midflight_abort(tmp_path: Path) -> None:
    store = PhoneEventStore(tmp_path)
    pipe = StreamPipeline(tmp_path)
    now = int(time.time() * 1000) - 2000

    assert pipe.save_module(
        module_id="custom.live_watch",
        role="adapter",
        output_kind="watch_event",
        input_adapters=["notification"],
        emit_to_watch=True,
        code=NOTIF_MEDIA_ADAPTER,
        raw_events=[],
    )["ok"]

    # 正在向 Watch 投递时，禁止通过 configure 或 save 原地改 input_adapters (H1)
    bad_cfg = pipe.configure_module("custom.live_watch", input_adapters=["media"])
    assert bad_cfg["ok"] is False
    bad_save = pipe.save_module(
        module_id="custom.live_watch",
        role="adapter",
        output_kind="watch_event",
        input_adapters=["media"],
        emit_to_watch=True,
        code=NOTIF_MEDIA_ADAPTER,
        raw_events=[],
    )
    assert bad_save["ok"] is False

    # 模拟 worker 读完模块快照后，配置被关闭再改为 media 并重开，同时写入 media #1：旧快照不得误确认 #1 (H1)
    old_snapshot = pipe.get_module("custom.live_watch")
    assert old_snapshot is not None
    assert pipe.configure_module("custom.live_watch", emit_to_watch=False)["ok"]
    assert pipe.configure_module("custom.live_watch", input_adapters=["media"])["ok"]
    assert pipe.configure_module("custom.live_watch", emit_to_watch=True)["ok"]
    store.ingest_events(
        "pixel",
        [_ev(1, now, adapter="media", event_type="media_playing", title="起点", summary="第1章", rule_id="media-playback")],
    )
    tail = store.stream_tail()
    # 旧快照尝试确认 tail 必须被拒绝
    assert pipe._ack_delivery_if_unchanged(old_snapshot, tail) is None
    assert pipe._delivery_offset("custom.live_watch") < tail

    # 下一轮 deliver_pending 用新订阅正常投递 media #1
    emitted: list[str] = []

    async def watch_emit(source: str, **kw: Any) -> str:
        emitted.append(f"{source}:{kw['key']}")
        return "ok"

    assert not await pipe.deliver_pending(store, watch_emit)
    assert emitted == ["phone.media_filtered:phone:pixel:media-1"]
    assert pipe._delivery_offset("custom.live_watch") == tail


@pytest.mark.asyncio
async def test_h2_m7_m9_l2_l3_curated_non_interaction_views(tmp_path: Path) -> None:
    store = PhoneEventStore(tmp_path)
    pipe = StreamPipeline(tmp_path)
    p_tool = PhonePipelineTool(store, pipe)
    now = int(time.time() * 1000) - 2000

    assert pipe.save_module(
        module_id="custom.notif_view",
        role="adapter",
        output_kind="watch_event",
        input_adapters=["notification"],
        code=NOTIF_MEDIA_ADAPTER,
        raw_events=[],
    )["ok"]

    store.ingest_events(
        "pixel",
        [
            _ev(1, now, adapter="notification", title="交易1", summary="支出 5 元"),
            _ev(2, now + 100, adapter="interaction", event_type="click", summary="tap"),
        ],
    )

    # 1. 首次未物化读取：回退必须只返回 notification #1，绝不泄出 interaction #2 (H2)
    r1 = pipe.read_curated(store, view_id="custom.notif_view", since_hours=1.0)
    assert r1["ok"] is True
    assert r1["mode"] == "raw_fallback"
    assert r1["fallback_reason"] == "not_materialized"
    assert r1["adapter"] == "notification"
    assert r1["input_adapters"] == ["notification"]
    r1_items = cast(list[dict[str, Any]], r1["items"])
    assert [it["adapter"] for it in r1_items] == ["notification"]

    # 2. 显式传 adapter="notification" 且 auto_materialize=True 走物化而非提前回退 (H2)
    r2 = pipe.read_curated(store, view_id="custom.notif_view", adapter="notification", auto_materialize=True, since_hours=1.0)
    assert r2["ok"] is True
    assert r2["mode"] == "curated"
    assert r2["curated_count"] == 1

    # 传不匹配 adapter 报错
    r_bad = pipe.read_curated(store, view_id="custom.notif_view", adapter="media", since_hours=1.0)
    assert r_bad["ok"] is False

    # 3. 追加 notification #3 和 interaction #4，混合读取只拼接 notification #3 (H2) + storage 正确算 gap (M7)
    store.ingest_events(
        "pixel",
        [
            _ev(3, now + 200, adapter="notification", title="交易2", summary="支出 8 元"),
            _ev(4, now + 300, adapter="interaction", event_type="scroll", summary="scroll"),
        ],
    )
    r3 = pipe.read_curated(store, view_id="custom.notif_view", since_hours=1.0)
    assert r3["mode"] == "hybrid"
    assert r3["curated_count"] == 1
    assert r3["raw_fallback_count"] == 1
    r3_items = cast(list[dict[str, Any]], r3["items"])
    raw_fb = [it for it in r3_items if it.get("origin") == "raw_fallback"]
    assert [it["event_id"] for it in raw_fb] == ["notification-3"]

    st1 = json.loads(str((await p_tool.invoke("s1", {"action": "storage"})).parts[0].value))
    v1 = next(v for v in st1["materialized_views"] if v["view_id"] == "custom.notif_view")
    assert v1["pending_raw_id_gap"] > 0 and v1["up_to_date"] is False

    # 物化吸收 #3 后，即便存在更大的 interaction #4，notif_view 仍 up_to_date=True (M7)
    assert pipe.materialize(store, view_id="custom.notif_view", since_hours=1.0)["ok"]
    st2 = json.loads(str((await p_tool.invoke("s2", {"action": "storage"})).parts[0].value))
    v2 = next(v for v in st2["materialized_views"] if v["view_id"] == "custom.notif_view")
    assert v2["pending_raw_id_gap"] == 0 and v2["up_to_date"] is True

    # 4. 关掉 interaction Filter 不改变纯 notification 视图的 pipeline_hash (L3)
    h_before = pipe.pipeline_hash("custom.notif_view")
    assert pipe.configure_module(BUILTIN_DENOISE_ID, enabled=False)["ok"]
    assert pipe.pipeline_hash("custom.notif_view") == h_before
    assert pipe.configure_module(BUILTIN_DENOISE_ID, enabled=True)["ok"]

    # 5. 切到无数据的 device 后 rebuild=True 必须清理旧 curated 行 (L2)
    assert pipe.configure_module("custom.notif_view", input_adapters=["device"])["ok"]
    m_empty = pipe.materialize(store, view_id="custom.notif_view", rebuild=True, since_hours=1.0)
    assert m_empty["ok"] is True and m_empty["rebuilt"] is True
    assert store.get_pipeline_watermark("custom.notif_view") is None
    assert pipe.read_curated(store, view_id="custom.notif_view", since_hours=1.0)["items"] == []

    # 6. 同 key 不同 source 的 watch_event 物化不互盖 (M9) + 等价 input_adapters 顺序哈希一致 (L3)
    assert pipe.save_module(
        module_id="custom.multi_src_key",
        role="adapter",
        output_kind="watch_event",
        input_adapters=["notification", "media"],
        code=SHARED_KEY_MULTI_SOURCE_ADAPTER,
        raw_events=[],
    )["ok"]
    h_nm = pipe.pipeline_hash("custom.multi_src_key")
    assert pipe.configure_module("custom.multi_src_key", input_adapters=["media", "notification"])["ok"]
    assert pipe.pipeline_hash("custom.multi_src_key") == h_nm

    store.ingest_events(
        "pixel",
        [_ev(5, now + 400, adapter="media", event_type="media_playing", title="曲目", summary="播放")],
    )
    mat_multi = pipe.materialize(store, view_id="custom.multi_src_key", since_hours=1.0)
    assert mat_multi["ok"] is True
    assert mat_multi["total_stored"] == 2


@pytest.mark.asyncio
async def test_m4_m5_m6_builtin_guard_filter_merge_isolation_and_registry_compat(tmp_path: Path) -> None:
    store = PhoneEventStore(tmp_path)
    pipe = StreamPipeline(tmp_path)
    now = int(time.time() * 1000) - 2000

    # M4: 内置会话模块不允许配置非 interaction 输入
    assert pipe.configure_module(BUILTIN_DIGEST_ID, input_adapters=["notification"])["ok"] is False
    assert pipe.configure_module(BUILTIN_WATCH_SESSIONS_ID, input_adapters=["notification"])["ok"] is False

    # M6: registry.json 对默认 interaction 模块省略 input_adapters，保持旧版兼容
    reg_raw = json.loads((tmp_path / "stream_pipeline" / "registry.json").read_text(encoding="utf-8"))
    for entry in reg_raw["modules"]:
        assert "input_adapters" not in entry

    # M5: 自定义 Filter 返回非整数 id 时混合归并不得崩溃；单模块异常不得阻断其他独立模块
    assert pipe.save_module(
        module_id="custom.str_id_filter",
        role="filter",
        code="""
def transform(events, context):
    return [{**e, "id": f"row:{e['id']}"} for e in events]
""",
        raw_events=[],
    )["ok"]
    store.ingest_events(
        "pixel",
        [
            _ev(1, now, adapter="notification", title="微信", summary="晚上吃饭吗"),
            _ev(2, now, adapter="interaction", event_type="click", summary="tap"),
            _ev(3, now + 100, adapter="media", event_type="media_playing", title="播放中", summary="起点"),
        ],
    )
    assert pipe.save_module(
        module_id="custom.cross_view",
        role="adapter",
        output_kind="watch_event",
        input_adapters=["notification", "media", "interaction"],
        raw_input=False,
        code=CROSS_ADAPTER,
        raw_events=[],
    )["ok"]
    raw = store.query_stream_events(adapters=["notification", "media", "interaction"], since_ms=0)
    view = pipe.run_view(raw, adapter_id="custom.cross_view")
    assert view["ok"], view
    assert len(cast(list[Any], view["items"])) == 3

    # 在 deliver_pending 中第一个模块报错，第二个独立模块仍正常投递 (M5)
    assert pipe.configure_module("custom.str_id_filter", enabled=False)["ok"]
    assert pipe.save_module(
        module_id="custom.a_broken",
        role="adapter",
        order=10,
        output_kind="watch_event",
        input_adapters=["notification"],
        emit_to_watch=True,
        code="def adapt(events, context):\n    if events: raise RuntimeError('boom')\n    return []",
        raw_events=[],
    )["ok"]
    assert pipe.save_module(
        module_id="custom.b_healthy",
        role="adapter",
        order=20,
        output_kind="watch_event",
        input_adapters=["media"],
        emit_to_watch=True,
        code=NOTIF_MEDIA_ADAPTER,
        raw_events=[],
    )["ok"]
    store.ingest_events(
        "pixel",
        [
            _ev(10, now + 200, adapter="notification", title="触发错误", summary="支出 1 元"),
            _ev(11, now + 300, adapter="media", event_type="media_playing", title="健康曲目", summary="播放"),
        ],
    )
    got: list[str] = []

    async def emit(source: str, **kw: Any) -> str:
        got.append(f"{source}:{kw['key']}")
        return "ok"

    errs = await pipe.deliver_pending(store, emit)
    assert len(errs) == 1 and "custom.a_broken" in errs[0]
    assert got == ["phone.media_filtered:phone:pixel:media-11"]


@pytest.mark.asyncio
async def test_l5_real_apply_http_ingest_wakes_sleeping_worker_and_short_batch_acks_tail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """L5: 直接走 plugin.apply() 注册的生产 on_events_ingested 与 stream worker，并在同一事件循环经 ASGI 客户端入库。"""
    seed_store = PhoneEventStore(tmp_path)
    seed_pipe = StreamPipeline(tmp_path)
    now = int(time.time() * 1000) - 1000

    # 预先写入仅采集、不直推 Watch 的规则，以及在线通知 Adapter
    seed_store.upsert_rule(
        PhoneSubscriptionRule(
            id="alipay-collect-only",
            adapter="notification",
            package="com.eg.android.AlipayGphone",
            actions=RuleActionsConfig(auto_cancel=True, emit_watch=False),
        )
    )
    seed_store.upsert_rule(
        PhoneSubscriptionRule(
            id="media-collect-only",
            adapter="media",
            actions=RuleActionsConfig(emit_watch=False),
        )
    )
    assert seed_pipe.save_module(
        module_id="custom.notif_only",
        role="adapter",
        output_kind="watch_event",
        input_adapters=["notification"],
        emit_to_watch=True,
        code=NOTIF_MEDIA_ADAPTER,
        raw_events=[],
    )["ok"]

    captured: dict[str, Any] = {}
    emitted_events: list[dict[str, Any]] = []
    got_live = asyncio.Event()
    spawned_tasks: list[asyncio.Task[Any]] = []
    runtime_handlers: list[Any] = []

    async def fake_start_phone_listener(
        ctx: Any,
        bridge: Any,
        *,
        event_store: PhoneEventStore,
        on_events_ingested: Any = None,
        on_interactions_ingested: Any = None,
    ) -> None:
        captured["bridge"] = bridge
        captured["event_store"] = event_store
        captured["on_events_ingested"] = on_events_ingested
        captured["on_interactions_ingested"] = on_interactions_ingested

    monkeypatch.setattr(phone_plugin_mod, "start_phone_listener", fake_start_phone_listener)

    # 拦截 apply 内部创建的 StreamPipeline 以便安装首轮完成屏障，不改变生产逻辑（跨线程安全通知主循环）
    orig_pipeline_cls = phone_plugin_mod.StreamPipeline
    loop = asyncio.get_running_loop()
    first_pass_done = asyncio.Event()

    def _capture_pipeline(data_root: Path) -> StreamPipeline:
        p = orig_pipeline_cls(data_root)
        captured["pipeline"] = p
        orig_mat_stream = p.materialize_streaming

        def _wrapped_mat_stream(*args: Any, **kwargs: Any) -> dict[str, object]:
            res = orig_mat_stream(*args, **kwargs)
            loop.call_soon_threadsafe(first_pass_done.set)
            return res

        p.materialize_streaming = _wrapped_mat_stream  # type: ignore[method-assign]
        return p

    monkeypatch.setattr(phone_plugin_mod, "StreamPipeline", _capture_pipeline)

    class _FakeWatch:
        async def emit(self, source: str, **kw: Any) -> str:
            emitted_events.append({"source": source, **kw})
            if kw.get("key") == "phone:pixel:notification-2":
                got_live.set()
            return str(kw.get("key") or "ok")

    class _FakeWatchChild:
        def __init__(self) -> None:
            self._watch = _FakeWatch()

        def require(self, _key: Any) -> Any:
            return self._watch

        @asynccontextmanager
        async def runtime_scope(self):
            yield

        async def effect(self, _fn: Any, *, label: str = "") -> None:
            return None

    class _FakeService:
        async def register(self, *args: Any, **kwargs: Any) -> None:
            return None

        async def declare_group(self, *args: Any, **kwargs: Any) -> None:
            return None

    class _FakeCtx:
        data_root = tmp_path

        def __init__(self) -> None:
            self._svc = _FakeService()
            self.incidents: list[tuple[str, str]] = []

        def require(self, _key: Any) -> Any:
            return self._svc

        async def provide(self, _key: Any, _val: Any) -> None:
            return None

        async def inject(self, _keys: Any, fn: Any, *, name: str = "") -> None:
            if name == "phone-watch-events":
                await fn(_FakeWatchChild())

        async def on(self, _event: Any, handler: Any) -> None:
            runtime_handlers.append(handler)

        async def spawn(self, coro: Any, *, name: str = "") -> Any:
            if name == "phone-stream-filter":
                task = asyncio.create_task(coro)
                spawned_tasks.append(task)
                return task
            coro.close()
            return None

        def report_incident(self, kind: str, detail: str) -> None:
            self.incidents.append((kind, detail))

    fake_ctx = _FakeCtx()
    await phone_plugin_mod.apply(cast(Any, fake_ctx))
    assert runtime_handlers, "apply 未注册 RUNTIME_STARTED 启动流式 worker"

    prod_store: PhoneEventStore = captured["event_store"]
    prod_pipe: StreamPipeline = captured["pipeline"]
    app = create_phone_app(
        captured["bridge"],
        event_store=prod_store,
        on_events_ingested=captured["on_events_ingested"],
        on_interactions_ingested=captured["on_interactions_ingested"],
    )

    await runtime_handlers[0](object())
    assert len(spawned_tasks) == 1
    worker = spawned_tasks[0]
    try:
        # 屏障确认 worker 完成首轮扫描并真正挂起到 wake_stream.wait()
        await asyncio.wait_for(first_pass_done.wait(), timeout=5)
        await asyncio.sleep(0.02)
        assert emitted_events == []

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            resp1 = await client.post(
                "/api/phone/events",
                json={
                    "device_id": "pixel",
                    "events": [
                        _ev(1, now + 50, adapter="notification", rule_id="alipay-collect-only", title="营销", summary="领券立减"),
                        _ev(2, now + 60, adapter="notification", rule_id="alipay-collect-only", title="交易", summary="支出 25 元"),
                        # 尾随不匹配的非交互事件（不触发 on_interactions_ingested，确保仅由 on_events_ingested 唤醒并推进短批水位到 tail）
                        _ev(3, now + 70, adapter="media", rule_id="media-collect-only", event_type="media_state", summary="tail-media"),
                    ],
                },
            )
            assert resp1.status_code == 200
            assert resp1.json()["accepted"] == 3

            await asyncio.wait_for(got_live.wait(), timeout=5)

            expected_tail = prod_store.stream_tail()
            for _ in range(100):
                if prod_pipe._delivery_offset("custom.notif_only") == expected_tail:
                    break
                await asyncio.sleep(0.01)

            # 重复提交相同 event_id 不再重投
            resp2 = await client.post(
                "/api/phone/events",
                json={
                    "device_id": "pixel",
                    "events": [
                        _ev(2, now + 60, adapter="notification", rule_id="alipay-collect-only", title="交易", summary="支出 25 元")
                    ],
                },
            )
            assert resp2.status_code == 200
            assert resp2.json()["accepted"] == 0
            await asyncio.sleep(0.05)
    finally:
        worker.cancel()
        with pytest.raises(asyncio.CancelledError):
            await worker

    # 仅经 Adapter 过滤投递 1 条（规则 emit_watch=False 无直通），且短批水位推进到含尾随 interaction 的 tail
    assert fake_ctx.incidents == []
    assert len(emitted_events) == 1
    assert emitted_events[0]["source"] == "phone.notif_filtered"
    assert emitted_events[0]["key"] == "phone:pixel:notification-2"
    assert prod_pipe._delivery_offset("custom.notif_only") == prod_store.stream_tail()


@pytest.mark.asyncio
async def test_r2_concurrency_revision_upgrade_and_storage_boundaries(tmp_path: Path) -> None:
    store = PhoneEventStore(tmp_path)
    pipe = StreamPipeline(tmp_path)
    p_tool = PhonePipelineTool(store, pipe)
    now = int(time.time() * 1000) - 2000

    # 1. H1 复现 #1：raw_input=False + 丢弃所有交互的 Filter，并发切为 raw_input=True 时旧轮不得误确认，且重扫产出 1 条
    assert pipe.save_module(
        module_id="custom.drop_all_inter",
        role="filter",
        code="def transform(events, context):\n    return []\n",
        raw_events=[],
    )["ok"]
    assert pipe.save_module(
        module_id="custom.raw_flip",
        role="adapter",
        output_kind="watch_event",
        input_adapters=["interaction"],
        raw_input=False,
        emit_to_watch=True,
        code=(
            "def adapt(events, context):\n"
            "    return [{'source': 'phone.raw_flip', 'title': 'ok', 'text': 'ok', 'key': f'k-{e[\"id\"]}', 'source_event_ids': [e['id']]} for e in events]\n"
        ),
        raw_events=[],
    )["ok"]
    store.ingest_events("pixel", [_ev(101, now, adapter="interaction", event_type="click", summary="kept-if-raw")])

    orig_run_view = pipe.run_view
    flipped_raw = False

    def _flip_raw_during_run_view(*args: Any, **kwargs: Any) -> dict[str, object]:
        nonlocal flipped_raw
        out = orig_run_view(*args, **kwargs)
        if not flipped_raw and kwargs.get("adapter_id") == "custom.raw_flip":
            flipped_raw = True
            assert pipe.configure_module("custom.raw_flip", raw_input=True)["ok"]
        return out

    raw_emitted: list[str] = []

    async def _raw_emit(source: str, **kw: Any) -> str:
        raw_emitted.append(f"{source}:{kw['key']}")
        return str(kw["key"])

    pipe.run_view = _flip_raw_during_run_view  # type: ignore[method-assign]
    try:
        errs_raw = await pipe.deliver_pending(store, _raw_emit)
    finally:
        pipe.run_view = orig_run_view  # type: ignore[method-assign]
    assert errs_raw == []
    assert len(raw_emitted) == 1
    assert pipe._delivery_offset("custom.raw_flip") == store.stream_tail()
    assert pipe.configure_module("custom.raw_flip", emit_to_watch=False)["ok"]
    assert pipe.configure_module("custom.drop_all_inter", enabled=False)["ok"]

    # 2. H1 复现 #2：关停 -> 通知切媒体 -> 重开并发时，旧轮不得把已切掉的通知 #1 发给 Watch
    assert pipe.save_module(
        module_id="custom.switch_src",
        role="adapter",
        output_kind="watch_event",
        input_adapters=["notification"],
        emit_to_watch=True,
        code=NOTIF_MEDIA_ADAPTER,
        raw_events=[],
    )["ok"]
    store.ingest_events(
        "pixel",
        [
            _ev(201, now + 10, adapter="notification", title="旧通知", summary="支出 10 元"),
            _ev(202, now + 20, adapter="media", title="新媒体", summary="播放中"),
        ],
    )
    orig_query = store.query_stream_events
    switched_src = False

    def _switch_during_query(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        nonlocal switched_src
        rows = orig_query(*args, **kwargs)
        if not switched_src and kwargs.get("adapters") == ("notification",):
            switched_src = True
            assert pipe.configure_module("custom.switch_src", emit_to_watch=False)["ok"]
            assert pipe.configure_module("custom.switch_src", input_adapters=["media"])["ok"]
            assert pipe.configure_module("custom.switch_src", emit_to_watch=True)["ok"]
            # 重开后追加一条媒体事件用于验证新订阅可投递
            store.ingest_events("pixel", [_ev(203, now + 30, adapter="media", title="切后媒体", summary="播放中")])
        return rows

    switched_emitted: list[dict[str, Any]] = []

    async def _switch_emit(source: str, **kw: Any) -> str:
        switched_emitted.append({"source": source, **kw})
        return str(kw["key"])

    store.query_stream_events = _switch_during_query  # type: ignore[method-assign]
    try:
        errs_sw = await pipe.deliver_pending(store, _switch_emit)
    finally:
        store.query_stream_events = orig_query  # type: ignore[method-assign]
    assert errs_sw == []
    assert all(e["source"] != "phone.notif_filtered" for e in switched_emitted)
    assert [e["key"] for e in switched_emitted] == ["phone:pixel:media-203"]
    assert pipe.configure_module("custom.switch_src", emit_to_watch=False)["ok"]

    # 3. M1：batch_size=1、两条待发，第一条 emit 期间保存新版，deliver_pending 自动重扫发完第二条不无限等待
    assert pipe.save_module(
        module_id="custom.rescan_mod",
        role="adapter",
        output_kind="watch_event",
        input_adapters=["notification"],
        raw_input=False,
        emit_to_watch=True,
        code=NOTIF_MEDIA_ADAPTER,
        raw_events=[],
    )["ok"]
    store.ingest_events(
        "pixel",
        [
            _ev(301, now + 40, adapter="notification", title="第一条", summary="支出 1 元"),
            _ev(302, now + 50, adapter="notification", title="第二条", summary="支出 2 元"),
        ],
    )
    pipe.materialize_batch_size = 1
    seen_keys: list[str] = []
    upgraded = False

    async def emit_with_midflight_save(source: str, **kw: Any) -> str:
        nonlocal upgraded
        seen_keys.append(str(kw["key"]))
        if not upgraded:
            upgraded = True
            res = pipe.save_module(
                module_id="custom.rescan_mod",
                role="adapter",
                code=NOTIF_MEDIA_ADAPTER + "\n# v2\n",
                raw_events=[],
            )
            assert res["ok"]
        return str(kw["key"])

    errs = await pipe.deliver_pending(store, emit_with_midflight_save)
    assert errs == []
    assert "phone:pixel:notification-301" in seen_keys
    assert "phone:pixel:notification-302" in seen_keys
    assert pipe._delivery_offset("custom.rescan_mod") == store.stream_tail()
    pipe.materialize_batch_size = 5000
    assert pipe.configure_module("custom.rescan_mod", emit_to_watch=False)["ok"]

    # 4. H2：read_curated(auto_materialize=True) 期间视图被改为 interaction，刷新后必须复核显式 adapter="notification"
    assert pipe.save_module(
        module_id="custom.flip_view",
        role="adapter",
        output_kind="watch_event",
        input_adapters=["notification"],
        code=NOTIF_MEDIA_ADAPTER,
        raw_events=[],
    )["ok"]
    orig_materialize = pipe.materialize

    def _flip_during_materialize(*args: Any, **kwargs: Any) -> dict[str, object]:
        out = orig_materialize(*args, **kwargs)
        pipe.configure_module("custom.flip_view", input_adapters=[])
        return out

    pipe.materialize = _flip_during_materialize  # type: ignore[method-assign]
    try:
        res_flip = pipe.read_curated(
            store, view_id="custom.flip_view", adapter="notification", auto_materialize=True, since_hours=1.0
        )
        assert res_flip["ok"] is False
    finally:
        pipe.materialize = orig_materialize  # type: ignore[method-assign]

    # 5. M1/M3：dispatch_watch 查库期间切换来源必须中止不得错发；save 试跑后改 watch_source 必须中止提交
    assert pipe.save_module(
        module_id="custom.dispatch_race",
        role="adapter",
        output_kind="watch_event",
        input_adapters=["notification"],
        emit_to_watch=True,
        code=NOTIF_MEDIA_ADAPTER,
        raw_events=[],
    )["ok"]
    dispatch_emitted: list[str] = []

    async def _dispatch_emit(source: str, **kw: Any) -> str:
        dispatch_emitted.append(f"{source}:{kw['key']}")
        return str(kw["key"])

    p_tool_live = PhonePipelineTool(store, pipe, watch_emit_getter=lambda: _dispatch_emit)
    raced_dispatch = False

    def _race_dispatch_query(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        nonlocal raced_dispatch
        rows = orig_query(*args, **kwargs)
        if not raced_dispatch and kwargs.get("adapters") == ("notification",):
            raced_dispatch = True
            assert pipe.configure_module("custom.dispatch_race", emit_to_watch=False)["ok"]
            assert pipe.configure_module("custom.dispatch_race", input_adapters=["media"])["ok"]
            assert pipe.configure_module("custom.dispatch_race", emit_to_watch=True)["ok"]
        return rows

    store.query_stream_events = _race_dispatch_query  # type: ignore[method-assign]
    try:
        res_disp = await p_tool_live.invoke(
            "dr1",
            {"action": "dispatch_watch", "module_id": "custom.dispatch_race", "dry_run": False, "since_hours": 1.0},
        )
    finally:
        store.query_stream_events = orig_query  # type: ignore[method-assign]
    disp_data = json.loads(str(res_disp.parts[0].value))
    assert disp_data["ok"] is False and disp_data.get("stale_config") is True
    assert dispatch_emitted == []
    assert pipe.configure_module("custom.dispatch_race", emit_to_watch=False)["ok"]

    # save 试跑后、提交前并发修改 watch_source -> 保存必须中止
    assert pipe.save_module(
        module_id="custom.save_race",
        role="adapter",
        output_kind="watch_event",
        watch_source="phone.good",
        code="def adapt(events, context):\n    return [{'source': context.get('watch_source', 'phone.good'), 'title': 't', 'text': 'x', 'key': 'k1'}]\n",
        raw_events=[],
    )["ok"]
    orig_save_module = pipe.save_module
    mutated_before_save = False

    def _mutate_then_save(*args: Any, **kwargs: Any) -> dict[str, object]:
        nonlocal mutated_before_save
        if not mutated_before_save and kwargs.get("module_id") == "custom.save_race":
            mutated_before_save = True
            assert pipe.configure_module("custom.save_race", watch_source="phone.mutated")["ok"]
        return orig_save_module(*args, **kwargs)

    pipe.save_module = _mutate_then_save  # type: ignore[method-assign]
    try:
        res_sr = await p_tool.invoke(
            "sr1",
            {
                "action": "save",
                "module_id": "custom.save_race",
                "role": "adapter",
                "code": "def adapt(events, context):\n    return [{'source': context.get('watch_source', 'phone.good'), 'title': 't', 'text': 'x', 'key': 'k1'}]\n# v2\n",
                "since_hours": 1.0,
            },
        )
    finally:
        pipe.save_module = orig_save_module  # type: ignore[method-assign]
    sr_data = json.loads(str(res_sr.parts[0].value))
    assert sr_data["ok"] is False and "并发修改" in str(sr_data.get("error") or "")

    # 6. M9 升级兼容：旧 watch_event 视图（旧 hash + 旧单键 k）升级后定向失效重建，无重复行；非 watch_event 哈希不变
    assert pipe.save_module(
        module_id="custom.legacy_watch",
        role="adapter",
        output_kind="watch_event",
        input_adapters=["notification"],
        code=NOTIF_MEDIA_ADAPTER,
        raw_events=[],
    )["ok"]
    # 模拟旧版 main 已落盘的旧 hash（不含 item_key_v=2）和旧单键 item_key
    store.upsert_curated_events(
        "custom.legacy_watch",
        [
            {
                "item_key": "phone:pixel:notification-301",
                "output_kind": "watch_event",
                "device_id": "pixel",
                "ts_ms": now + 40,
                "end_ts_ms": now + 40,
                "package_name": "pkg",
                "event_type": "watch_event",
                "summary": "旧键记录",
                "source_start_id": 1,
                "source_end_id": 1,
                "source_ids": [1],
                "payload": {"source": "phone.notif_filtered", "key": "phone:pixel:notification-301"},
            }
        ],
        last_raw_id=1,
        pipeline_hash="legacy_hash_without_item_key_v2",
        raw_processed=1,
        reset=True,
    )
    mat_upg = pipe.materialize(store, view_id="custom.legacy_watch", since_hours=1.0)
    assert mat_upg["ok"] is True and mat_upg["rebuilt"] is True
    cur_rows = store.query_curated_events(view_id="custom.legacy_watch", since_hours=1.0, limit=20)
    keys_for_301 = [
        r for r in cur_rows if cast(dict[str, Any], r["payload"]).get("key") == "phone:pixel:notification-301"
    ]
    assert len(keys_for_301) == 1
    assert keys_for_301[0]["item_key"] == "phone.notif_filtered\x1fphone:pixel:notification-301"

    # 7. Low：Shell 模块省略 runtime 自动沿用 shell；在线调换 input_adapters 顺序不触发报错
    assert pipe.save_module(
        module_id="custom.shell_mod",
        role="adapter",
        runtime="shell",
        output_kind="custom",
        code='echo \'{"status":"ok","items":[]}\'',
        raw_events=[],
    )["ok"]
    res_sh = await p_tool.invoke(
        "sh2",
        {
            "action": "save",
            "module_id": "custom.shell_mod",
            "role": "adapter",
            "code": 'echo \'{"status":"ok","items":[]}\'\n# v2',
            "since_hours": 1.0,
        },
    )
    sh_data = json.loads(str(res_sh.parts[0].value))
    assert sh_data["ok"] and sh_data["saved"]["runtime"] == "shell"

    assert pipe.save_module(
        module_id="custom.order_eq",
        role="adapter",
        output_kind="watch_event",
        input_adapters=["notification", "media"],
        emit_to_watch=True,
        code=NOTIF_MEDIA_ADAPTER,
        raw_events=[],
    )["ok"]
    assert pipe.configure_module("custom.order_eq", input_adapters=["media", "notification"])["ok"]
    assert pipe.configure_module("custom.order_eq", emit_to_watch=False)["ok"]

    # 8. L2/M7：48h 前的低 ID 事件在先按 1 小时物化后不会由增量 72 小时补回，需提示 rebuild=true，且 storage 区分尾部追平与历史覆盖
    old_ts = now - 48 * 3_600_000
    store.ingest_events(
        "pixel",
        [
            _ev(401, old_ts, adapter="notification", title="48h前", summary="支出 99 元"),
            _ev(402, now + 60, adapter="notification", title="刚刚", summary="支出 12 元"),
        ],
    )
    mat_1h = pipe.materialize(store, view_id="custom.legacy_watch", since_hours=1.0, rebuild=True)
    assert mat_1h["ok"] is True
    mat_72h_inc = pipe.materialize(store, view_id="custom.legacy_watch", since_hours=72.0, rebuild=False)
    assert mat_72h_inc["ok"] is True and "rebuild=true" in str(mat_72h_inc.get("incremental_note") or "")
    st_res = await p_tool.invoke("st_hist", {"action": "storage"})
    st_data = json.loads(str(st_res.parts[0].value))
    lw_stat = next(v for v in st_data["materialized_views"] if v["view_id"] == "custom.legacy_watch")
    assert lw_stat["tail_caught_up"] is True
    assert lw_stat["oldest_raw_ts_ms"] <= old_ts
    assert lw_stat["oldest_stored_ts_ms"] > old_ts
    assert "rebuild=true" in str(lw_stat.get("history_note") or "")
    # 按提示 rebuild=True 后补齐 48h 前的低 ID 历史事件
    mat_72h_reb = pipe.materialize(store, view_id="custom.legacy_watch", since_hours=72.0, rebuild=True)
    assert mat_72h_reb["ok"] is True and mat_72h_reb["rebuilt"] is True
    st_after = json.loads(str((await p_tool.invoke("st_hist2", {"action": "storage"})).parts[0].value))
    lw_after = next(v for v in st_after["materialized_views"] if v["view_id"] == "custom.legacy_watch")
    assert lw_after["oldest_stored_ts_ms"] == old_ts


@pytest.mark.asyncio
async def test_r3_filter_aba_delivery_and_save_filter_dependency(tmp_path: Path) -> None:
    """R3 回归：Filter 禁用->启用->禁用 ABA 不会导致交互漏投误确认；save/direct save_module 也会校验前置 Filter 链。"""
    store = PhoneEventStore(tmp_path)
    pipe = StreamPipeline(tmp_path)
    p_tool = PhonePipelineTool(store, pipe)
    now = int(time.time() * 1000) - 2000

    # 1. H1 Filter ABA：先禁用 drop_all Filter，Adapter 订阅 interaction + notification 且 raw_input=False
    assert pipe.save_module(
        module_id="custom.aba_drop_filter",
        role="filter",
        code="def transform(events, context):\n    return []\n",
        raw_events=[],
    )["ok"]
    assert pipe.configure_module("custom.aba_drop_filter", enabled=False)["ok"]
    assert pipe.save_module(
        module_id="custom.aba_mixed",
        role="adapter",
        output_kind="watch_event",
        input_adapters=["interaction", "notification"],
        raw_input=False,
        emit_to_watch=True,
        code=(
            "def adapt(events, context):\n"
            "    return [{'source': f'phone.{e[\"adapter\"]}', 'title': e.get('summary') or 'ev', "
            "'text': e.get('summary') or 'ev', 'key': f'aba-{e[\"id\"]}', 'source_event_ids': [e['id']]} for e in events]\n"
        ),
        raw_events=[],
    )["ok"]
    store.ingest_events(
        "pixel",
        [
            _ev(1, now, adapter="interaction", event_type="click", summary="inter-1"),
            _ev(2, now + 10, adapter="notification", title="notif-2", summary="notif-2"),
        ],
    )

    orig_run_view = pipe.run_view
    toggled = False

    def _toggle_filter_aba(*args: Any, **kwargs: Any) -> dict[str, object]:
        nonlocal toggled
        if not toggled and kwargs.get("adapter_id") == "custom.aba_mixed":
            toggled = True
            # 模拟投递前校验通过后短暂启用 Filter，run_view 结束后再禁用回原状（ABA）
            assert pipe.configure_module("custom.aba_drop_filter", enabled=True)["ok"]
            out = orig_run_view(*args, **kwargs)
            assert pipe.configure_module("custom.aba_drop_filter", enabled=False)["ok"]
            return out
        return orig_run_view(*args, **kwargs)

    aba_emitted: list[str] = []

    async def _aba_emit(source: str, **kw: Any) -> str:
        aba_emitted.append(f"{source}:{kw['key']}")
        return str(kw["key"])

    pipe.run_view = _toggle_filter_aba  # type: ignore[method-assign]
    try:
        errs = await pipe.deliver_pending(store, _aba_emit)
    finally:
        pipe.run_view = orig_run_view  # type: ignore[method-assign]

    assert errs == []
    assert sorted(aba_emitted) == ["phone.interaction:aba-1", "phone.notification:aba-2"]
    assert pipe._delivery_offset("custom.aba_mixed") == store.stream_tail()
    assert pipe.configure_module("custom.aba_mixed", emit_to_watch=False)["ok"]

    # 2. M3 save 工具路径：旧 Filter 过滤全部交互，试跑通过后、提交前禁用 Filter -> 必须中止保存
    assert pipe.configure_module("custom.aba_drop_filter", enabled=True)["ok"]
    bad_code = "def adapt(events, context):\n    if events:\n        raise RuntimeError('boom')\n    return []\n"
    orig_save = pipe.save_module
    flipped_on_tool_save = False

    def _disable_filter_before_tool_save(*args: Any, **kwargs: Any) -> dict[str, object]:
        nonlocal flipped_on_tool_save
        if not flipped_on_tool_save and kwargs.get("module_id") == "custom.filter_dep_tool":
            flipped_on_tool_save = True
            assert pipe.configure_module("custom.aba_drop_filter", enabled=False)["ok"]
        return orig_save(*args, **kwargs)

    pipe.save_module = _disable_filter_before_tool_save  # type: ignore[method-assign]
    try:
        res_tool = await p_tool.invoke(
            "fdep1",
            {
                "action": "save",
                "module_id": "custom.filter_dep_tool",
                "role": "adapter",
                "output_kind": "watch_event",
                "code": bad_code,
                "since_hours": 1.0,
            },
        )
    finally:
        pipe.save_module = orig_save  # type: ignore[method-assign]
    tool_data = json.loads(str(res_tool.parts[0].value))
    assert tool_data["ok"] is False and "Filter" in str(tool_data.get("error") or "")
    assert pipe.get_module("custom.filter_dep_tool") is None

    # 3. M3 直接 save_module 路径：试跑期间禁用前置 Filter -> 提交前同样中止
    assert pipe.configure_module("custom.aba_drop_filter", enabled=True)["ok"]
    orig_test_code = pipe.test_code
    flipped_on_direct_save = False

    def _disable_filter_during_direct_test(*args: Any, **kwargs: Any) -> dict[str, object]:
        nonlocal flipped_on_direct_save
        out = orig_test_code(*args, **kwargs)
        if not flipped_on_direct_save:
            flipped_on_direct_save = True
            assert pipe.configure_module("custom.aba_drop_filter", enabled=False)["ok"]
        return out

    pipe.test_code = _disable_filter_during_direct_test  # type: ignore[method-assign]
    try:
        res_direct = pipe.save_module(
            module_id="custom.filter_dep_direct",
            role="adapter",
            output_kind="watch_event",
            code=bad_code,
            raw_events=[{"id": 1, "adapter": "interaction", "ts_ms": now, "summary": "x"}],
        )
    finally:
        pipe.test_code = orig_test_code  # type: ignore[method-assign]
    assert res_direct["ok"] is False and "Filter" in str(res_direct.get("error") or "")
    assert pipe.get_module("custom.filter_dep_direct") is None



from __future__ import annotations

import asyncio
import importlib.util
import json
import time
from pathlib import Path
import sys
from unittest.mock import AsyncMock


def _load_mods():
    root = Path(__file__).resolve().parents[2] / "plugins" / "phone_use"
    if "phone_use_events_test_pkg" not in sys.modules:
        spec = importlib.util.spec_from_file_location(
            "phone_use_events_test_pkg",
            root / "contract.py",
            submodule_search_locations=[str(root)],
        )
        assert spec is not None and spec.loader is not None
        pkg = importlib.util.module_from_spec(spec)
        sys.modules["phone_use_events_test_pkg"] = pkg
        spec.loader.exec_module(pkg)
        for mod in ("contract", "safety", "bridge", "events", "pipeline", "tools", "server"):
            m_spec = importlib.util.spec_from_file_location(
                f"phone_use_events_test_pkg.{mod}",
                root / f"{mod}.py",
            )
            assert m_spec is not None and m_spec.loader is not None
            m = importlib.util.module_from_spec(m_spec)
            sys.modules[f"phone_use_events_test_pkg.{mod}"] = m
            m_spec.loader.exec_module(m)
            setattr(pkg, mod, m)
    pkg = sys.modules["phone_use_events_test_pkg"]
    return pkg.events, pkg.tools, pkg.server


events_mod, tools_mod, server_mod = _load_mods()
PhoneEventStore = events_mod.PhoneEventStore
PhoneSubscriptionRule = events_mod.PhoneSubscriptionRule
default_rules = events_mod.default_rules
DeviceSubscribeTool = tools_mod.DeviceSubscribeTool


def test_rule_exclude_packages_validation_and_matching():
    rule = PhoneSubscriptionRule(
        id="appops-sensors",
        adapter="appops",
        package="*",
        exclude_packages=[" com.google.android.as ", "", "com.google.android.as"],
    )
    assert rule.exclude_packages == ["com.google.android.as"]
    wire = rule.to_wire()
    assert wire["exclude_packages"] == ["com.google.android.as"]
    assert not rule.matches_package("com.google.android.as")
    assert rule.matches_package("com.tencent.mm")

    inline = PhoneSubscriptionRule(
        id="inline",
        adapter="appops",
        package="*, !com.google.android.as",
    )
    assert not inline.matches_package("com.google.android.as")
    assert inline.matches_package("cn.kaiheila")


def test_legacy_rules_json_compatible(tmp_path: Path):
    rules_path = tmp_path / "rules.json"
    rules_path.write_text(
        json.dumps(
            {
                "rules_version": 4,
                "rules": [
                    {
                        "id": "legacy-appops",
                        "enabled": True,
                        "adapter": "appops",
                        "package": "*",
                        "match": {"ops": ["RECORD_AUDIO"]},
                        "actions": {"delivery": "batch"},
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    store = PhoneEventStore(tmp_path)
    listed = store.list_rules()
    assert listed["rules_version"] == 4
    assert listed["rules"][0]["exclude_packages"] == []


def test_default_rules_block_pixel_asi_noise():
    rules = {r.id: r for r in default_rules()}
    appops = rules["appops-sensors"]
    assert appops.package == "*"
    assert "com.google.android.as" in appops.exclude_packages
    assert not appops.matches_package("com.google.android.as")
    assert appops.matches_package("com.tencent.mm")


def test_device_subscribe_persists_and_pushes_exclude_packages(tmp_path: Path):
    store = PhoneEventStore(tmp_path)
    bridge = AsyncMock()
    bridge.push_rules = AsyncMock(return_value=1)
    tool = DeviceSubscribeTool(store, bridge)

    args = asyncio.run(
        tool.prepare(
            {
                "action": "upsert",
                "rule": {
                    "id": "appops-sensors",
                    "adapter": "appops",
                    "package": "*",
                    "exclude_packages": ["com.google.android.as"],
                    "match": {"ops": ["FINE_LOCATION", "CAMERA", "RECORD_AUDIO"]},
                    "actions": {"cooldown_s": 120, "delivery": "batch"},
                },
            }
        )
    )
    assert isinstance(args, dict)
    res = asyncio.run(tool.invoke("k1", args))
    assert res.outcome == "success"
    bridge.push_rules.assert_awaited_once()
    pushed_payload = bridge.push_rules.call_args.args[0]
    appops = [r for r in pushed_payload["rules"] if r["id"] == "appops-sensors"][0]
    assert appops["exclude_packages"] == ["com.google.android.as"]

    reloaded = PhoneEventStore(tmp_path).find_rule("appops-sensors")
    assert reloaded is not None
    assert reloaded.exclude_packages == ["com.google.android.as"]


def test_purge_events_removes_only_target_noise(tmp_path: Path):
    store = PhoneEventStore(tmp_path)
    store.ingest_events(
        "dev-1",
        [
            {
                "event_id": "e1",
                "ts_ms": int(time.time() * 1000) - 2000,
                "adapter": "appops",
                "event_type": "op_start",
                "rule_id": "appops-sensors",
                "package_name": "com.google.android.as",
                "title": "Android System Intelligence 开启 RECORD_AUDIO",
                "summary": "RECORD_AUDIO active=true",
                "payload": {},
            },
            {
                "event_id": "e2",
                "ts_ms": int(time.time() * 1000) - 1000,
                "adapter": "notification",
                "event_type": "notification_posted",
                "rule_id": "wechat-notifications",
                "package_name": "com.tencent.mm",
                "title": "微信",
                "summary": "hi",
                "payload": {},
            },
        ],
    )
    removed = store.purge_events(package_name="com.google.android.as", adapter="appops")
    assert removed == 1
    recent = store.query_recent_events(since_hours=720)
    assert [e["event_id"] for e in recent["events"]] == ["e2"]


def test_bundled_apk_version_matches_file():
    root = Path(__file__).resolve().parents[2] / "plugins" / "phone_use"
    assert server_mod.BUNDLED_SHELL_VERSION == "0.9.0"
    assert (root / f"akashic-shell-v{server_mod.BUNDLED_SHELL_VERSION}.apk").is_file()


def test_interactions_are_archive_only(tmp_path: Path):
    from fastapi.testclient import TestClient

    store = PhoneEventStore(tmp_path)
    notify = AsyncMock()
    app = server_mod.create_phone_app(server_mod.PhoneBridge(), event_store=store, on_events_ingested=notify)
    click = {"event_id": "ui:1", "adapter": "interaction", "event_type": "click",
             "package_name": "org.example.reader", "payload": {"control": "定时关闭", "selected": True}}
    ordinary = {"event_id": "media:1", "adapter": "media", "package_name": "org.example.reader"}
    blocked = [{**ordinary, "event_id": pkg, "package_name": pkg} for pkg in (
        "com.ss.android.lark", "com.larksuite.suite.beta", "com.volcengine.corplink", "com.arraynetworks.authentication",
        "com.didi.es.psngr", "com.tencent.wemeet.app:push", "com.azure.authenticator", "com.google.android.apps.authenticator2",
    )]
    with TestClient(app) as client:
        with client.websocket_connect("/api/phone/ws") as ws:
            ws.send_json({"type": "hello", "device_id": "test", "supports_snapshot_ref": True,
                          "supports_events": True, "supports_tree_v2": True, "shell_version": "0.9.0"})
            assert ws.receive_json()["interaction_archive"] is True

        def send(batch):
            reply = client.post("/api/phone/events", json={"device_id": "test", "events": batch})
            assert reply.status_code == 200 and reply.json()["ok"]
            return reply.json()["accepted"]

        assert send([click, *blocked]) == 1
        assert send([{**click, "event_id": "deny:" + e["event_id"], "package_name": e["package_name"]} for e in blocked]) == 0
        assert send([click]) == 0
        notify.assert_not_awaited()
        assert send([{**click, "event_id": "ui:2"}, ordinary]) == 2
        notify.assert_awaited_once()
        assert [ev.adapter for ev in notify.await_args.args[0]] == ["media"]
    assert store.query_recent_events()["count"] == 3
    assert tools_mod.PhoneEventsInput(adapter="interaction").adapter == "interaction"
    rows = store.query_recent_events(adapter="interaction")
    assert rows["count"] == 2 and rows["events"][0]["payload"] == click["payload"]


def test_v2_ack_retry_rejection_and_retention(tmp_path: Path):
    from fastapi.testclient import TestClient

    store = PhoneEventStore(tmp_path)
    app = server_mod.create_phone_app(server_mod.PhoneBridge(), event_store=store)
    base = dict(adapter='interaction', event_id='ui2:a', package_name='player', ts_ms=int(time.time()*1000))
    with TestClient(app) as client:
        def post(*items):
            return client.post('/api/phone/events', json={'device_id': 'pixel', 'events': items}).json()['interaction_receipts']
        assert post(base, dict(base, event_id='ui2:b', package_name='com.ss.android.lark')) == {'ui2:a': 'stored', 'ui2:b': 'rejected'}
        assert post(base) == {'ui2:a': 'duplicate'}
        assert post(dict(base, payload={'checked': True})) == {'ui2:a': 'conflict'}
        assert post(dict(base, package_name='other')) == {'ui2:a': 'conflict'}
        post(dict(base, event_id='ui:legacy'), dict(base, event_id='ui2:new'), dict(base, event_id='media:1', adapter='media'))
    with store._connect() as db:
        db.execute("UPDATE events SET received_at_ms=0 WHERE event_id != 'ui2:new'")
    store._next_sweep = 0
    store.query_recent_events()
    with store._connect() as db:
        assert {r[0] for r in db.execute('SELECT event_id FROM events')} == {'ui:legacy', 'media:1', 'ui2:new'}

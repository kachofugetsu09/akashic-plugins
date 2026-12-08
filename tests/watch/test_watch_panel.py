from __future__ import annotations

from datetime import date, datetime
import importlib
import json
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from plugins.ledger.contract import ContentPart, Message, MessagePage, Output
from plugins.ui.contract import PluginUiRpcInvalidRequest
from plugins.watch import panel


TZ = ZoneInfo("Asia/Shanghai")


class _FakeReader:
    def __init__(self, messages: list[Message] | None = None) -> None:
        self._messages = messages or []

    def read_tail(
        self,
        *,
        before_seq: int | None = None,
        through_seq: int | None = None,
        limit: int = 200,
    ) -> MessagePage:
        _ = through_seq
        rows = self._messages
        if before_seq is not None:
            rows = [m for m in rows if m.seq < before_seq]
        sliced = rows[-limit:]
        return MessagePage(
            messages=tuple(sliced),
            attachments={},
            bindings={},
            through_seq=rows[-1].seq if rows else 0,
            has_more=len(rows) > len(sliced),
        )


def test_read_status_skips_heavy_day_scan(tmp_path: Path) -> None:
    log_dir = tmp_path / "log"
    log_dir.mkdir()
    day = date(2026, 11, 22)
    now = datetime(2026, 11, 22, 23, 30, tzinfo=TZ)

    assert panel.read_status(tmp_path, day, _FakeReader(), now) == {"has_ticks": False, "said": 0}

    (log_dir / "2026-11-22.md").write_text(
        "- 23:10 #e1 [phone.app] X 停留 19s → log｜常规（s1）\n",
        encoding="utf-8",
    )
    msg = Message(
        message_id="m1",
        session_id="main",
        seq=1,
        recorded_at=now,
        author="assistant",
        source="proactive",
        body=Output(parts=(ContentPart(kind="text", value="提醒你"),), finish="complete"),
    )
    res = panel.read_status(tmp_path, day, _FakeReader([msg]), now)
    assert res == {"has_ticks": True, "said": 1}


def test_compact_ticks_and_read_log_verdicts_split_and_paginate(tmp_path: Path) -> None:
    log_dir = tmp_path / "log"
    log_dir.mkdir()
    day = date(2026, 11, 22)
    lines = [
        "- 10:00 #e1 [phone.appops] A → log｜noise1（s1）",
        "- 10:00 #e2 [phone.app] B → log｜noise2（s2）",
        "- 10:00 #e3 [ucd] 考试通知 → wake｜重要（s3）",
        "- 10:00 #e4 [phone.appops] C → log｜noise3（s4）",
        "- 10:05 #e5 [phone.device] 充电 → log｜noise4（s5）",
    ]
    (log_dir / "2026-11-22.md").write_text("\n".join(lines) + "\n", encoding="utf-8")

    ticks = panel.read_ticks(tmp_path, day)
    compacted = panel.compact_ticks_for_day(ticks)
    assert len(compacted) == 2

    v0 = compacted[0]["verdicts"]
    assert isinstance(v0, list)
    assert v0[0] == {
        "to": "log_summary",
        "count": 2,
        "sources": {"phone.appops": 1, "phone.app": 1},
        "from_seq": 0,
        "to_seq": 2,
    }
    assert v0[1]["to"] == "wake"
    assert v0[1]["id"] == "e3"
    assert v0[2] == {
        "to": "log_summary",
        "count": 1,
        "sources": {"phone.appops": 1},
        "from_seq": 2,
        "to_seq": 3,
    }

    v1 = compacted[1]["verdicts"]
    assert isinstance(v1, list)
    assert v1[0] == {
        "to": "log_summary",
        "count": 1,
        "sources": {"phone.device": 1},
        "from_seq": 3,
        "to_seq": 4,
    }

    # Slice [0:2] reversed -> newest first (#e2 then #e1)
    p1 = panel.read_log_verdicts(tmp_path, day, start=0, end=2, offset=0, limit=1)
    assert p1["total"] == 2
    assert p1["next_offset"] == 1
    assert [it["id"] for it in p1["items"]] == ["e2"]

    p2 = panel.read_log_verdicts(tmp_path, day, start=0, end=2, offset=1, limit=1)
    assert p2["next_offset"] is None
    assert [it["id"] for it in p2["items"]] == ["e1"]

    # Slice [2:4] across ticks -> #e5 then #e4
    p3 = panel.read_log_verdicts(tmp_path, day, start=2, end=4)
    assert [it["id"] for it in p3["items"]] == ["e5", "e4"]


def test_read_log_verdicts_enforces_byte_budget(tmp_path: Path) -> None:
    log_dir = tmp_path / "log"
    log_dir.mkdir()
    day = date(2026, 11, 22)
    big_why = "x" * 600
    lines = [
        f"- 12:00 #e{i} [phone.appops] title-{i} → log｜{big_why}（s{i}）"
        for i in range(10)
    ]
    (log_dir / "2026-11-22.md").write_text("\n".join(lines) + "\n", encoding="utf-8")

    res = panel.read_log_verdicts(tmp_path, day, start=0, end=10, offset=0, limit=200, max_bytes=2000)
    assert 1 <= len(res["items"]) < 10
    assert res["next_offset"] == len(res["items"])
    assert len(json.dumps(res, ensure_ascii=False).encode("utf-8")) <= 2200


def test_parse_int_arg_validation() -> None:
    assert panel.parse_int_arg({}, "offset", default=0) == 0
    assert panel.parse_int_arg({"limit": 10}, "limit", minimum=1, maximum=200) == 10
    for bad in ({"offset": "0"}, {"offset": True}, {"offset": -1}, {"limit": 201}):
        with pytest.raises(PluginUiRpcInvalidRequest):
            panel.parse_int_arg(bad, next(iter(bad)), minimum=0 if "offset" in bad else 1, maximum=200)


def test_read_ticks_attaches_question_note_and_keeps_system_notes(tmp_path: Path) -> None:
    log_dir = tmp_path / "log"
    log_dir.mkdir()
    day = date(2026, 12, 8)
    (log_dir / "2026-12-08.md").write_text(
        "\n".join([
            "- 02:04 回看一行：进行中（会话 programmatic:watch-20261208-020424-question）",
            "- 02:04 回看一行：complete（会话 programmatic:watch-20261208-020424-question）",
            "- 02:04 回看的一行：接成来源｜docker ps：足迹里你去了 63 轮，从 11-18 到 12-06。",
            "- 05:09 改了开口的规矩，已存下改动前后的样子",
            "- 05:09 回看的一行：押中｜未匹配回合的孤立记录",
        ]) + "\n",
        encoding="utf-8",
    )

    ticks = panel.read_ticks(tmp_path, day)
    assert len(ticks) == 2
    t0 = ticks[0]
    assert t0["at"] == "02:04"
    rounds0 = t0["rounds"]
    assert isinstance(rounds0, list)
    assert len(rounds0) == 1
    assert rounds0[0]["status"] == "complete"
    assert rounds0[0]["question_note"] == "接成来源｜docker ps：足迹里你去了 63 轮，从 11-18 到 12-06。"
    assert t0["notes"] == []

    t1 = ticks[1]
    assert t1["notes"] == [
        {"text": "改了开口的规矩，已存下改动前后的样子"},
        {"text": "回看的一行：押中｜未匹配回合的孤立记录"},
    ]


def test_read_ledger_parses_metrics_dedupes_active_and_reads_queues(tmp_path: Path) -> None:
    (tmp_path / "questions.md").write_text(
        "\n".join([
            "# 没想明白的事",
            "",
            "## 我在数的",
            "- **主动消息 3 日被接话率**（近 3 天主动 / 2h 内被接话）｜只追它会把你带歪 → 看住那一头的数：**近 7 天漏报件数**。",
            "- `2026-12-08`：主动 3 日 13 条 / 接话 5 条；近 7 天漏报 2 件（12-07 停号、12-08 丢件）；`inbox` 超 24h 积压 0 条。",
            "",
            "- [2026-12-06][拼] 把这几天各处的行并排看一遍",
            "- [2026-12-08][查] gh pr：足迹里你去了 59 轮，从 11-18 到 12-08。",
            "- [2026-12-08][查] gh pr：足迹里你去了 59 轮，从 11-18 到 12-08。",
            "- [2026-12-10][试] 深夜轻提醒｜我在试：23:30 改轻提醒｜预期验证：不跳过｜截止前检查：12-10 对照｜退出条件：连续 2 晚无回应",
            "- [2026-12-14][说] 对一次开口的去向 〔回看 1 回〕",
            "- [2026-12-14][猜] 褪黑素软糖是否把入睡往前拉",
        ]) + "\n",
        encoding="utf-8",
    )
    (tmp_path / "waiting.md").write_text(
        "- [2026-12-09][说] 叫醒主Agent 12-08 10:31「顺丰单号已经发出，预计明天到达」\n",
        encoding="utf-8",
    )
    (tmp_path / "unseen.md").write_text(
        "- 2026-12-08 [2026-12-08 09:20] #e9 [phone.noti] 微信 [图片]\n",
        encoding="utf-8",
    )
    (tmp_path / "changes.md").write_text(
        "## 2026-12-08\n改之前：\n- 开口时机：旧规则\n改之后：\n- 开口时机：新规则\n",
        encoding="utf-8",
    )
    (tmp_path / "archive.md").write_text(
        "\n".join([
            "- 2026-12-06 已触发：[长期] 旧嘱托一条",
            "- 2026-12-07 [说] 叫醒主Agent 12-07 22:45「花月哥哥，这个签字表做好了」 → 没动静",
            "- 2026-12-08 [查] docker ps：足迹里你去了 63 轮，从 11-18 到 12-06。 → 接成来源",
        ]) + "\n",
        encoding="utf-8",
    )

    ledger = panel.read_ledger(tmp_path, date(2026, 12, 8))
    metrics = ledger["metrics"]
    assert isinstance(metrics, dict)
    assert len(metrics["defs"]) == 1
    assert metrics["defs"][0]["name"] == "主动消息 3 日被接话率"
    assert metrics["defs"][0]["guard"] == "**近 7 天漏报件数**"
    assert len(metrics["snapshots"]) == 1
    assert [c["head"] for c in metrics["snapshots"][0]["clauses"]] == [
        "主动 3 日 13 条 / 接话 5 条",
        "近 7 天漏报 2 件",
        "`inbox` 超 24h 积压 0 条",
    ]
    assert metrics["snapshots"][0]["clauses"][1]["detail"] == "12-07 停号、12-08 丢件"

    active = ledger["active"]
    assert isinstance(active, list)
    assert len(active) == 5
    gh_item = next(row for row in active if row["kind"] == "查")
    assert gh_item["count"] == 2
    assert gh_item["visits"] == 59
    try_item = next(row for row in active if row["kind"] == "试")
    assert [p["label"] for p in try_item["parts"]] == ["主题", "我在试", "预期验证", "截止前检查", "退出条件"]

    assert len(ledger["waiting"]) == 1
    assert len(ledger["unseen"]) == 1
    assert ledger["unseen"][0]["source"] == "phone.noti"
    assert ledger["changes"] == [{"date": "2026-12-08", "before": ["- 开口时机：旧规则"], "after": ["- 开口时机：新规则"]}]
    archive = ledger["archive"]
    assert isinstance(archive, dict)
    assert archive["total"] == 2
    assert archive["by_result"] == {"没动静": 1, "接成来源": 1}
    assert ledger["counts"]["check"] == 1
    assert ledger["counts"]["total_active"] == 5


def test_annotate_said_outcomes_matches_waiting_and_archive(tmp_path: Path) -> None:
    (tmp_path / "waiting.md").write_text(
        "- [2026-12-09][说] 叫醒主Agent 12-08 10:31「花月哥哥，三方协议顺丰快递已发出，单号是 SF12345」\n",
        encoding="utf-8",
    )
    (tmp_path / "archive.md").write_text(
        "- 2026-12-08 [说] 叫醒主Agent 12-08 08:15「花月哥哥，昨夜睡眠呼吸指标一切正常，放心」 → 看了\n",
        encoding="utf-8",
    )
    talk = [
        {"at": "08:15", "kind": "push", "text": "花月哥哥，昨夜睡眠呼吸指标一切正常，放心休息。"},
        {"at": "10:30", "kind": "push", "text": "花月哥哥，三方协议顺丰快递已发出，单号是 SF12345，明天送达"},
        {"at": "11:00", "kind": "user", "text": "好"},
    ]
    ticks: list[dict[str, object]] = [
        {"at": "10:30", "rounds": [{"left": [{"kind": "said", "text": "花月哥哥，三方协议顺丰快递已发出，单号是 SF12345，明天送达"}]}]},
    ]
    panel.annotate_said_outcomes(tmp_path, date(2026, 12, 8), talk, ticks)
    assert talk[0]["outcome"] == "看了"
    assert talk[1]["outcome"] == "等回音"
    assert "outcome" not in talk[2]
    assert ticks[0]["rounds"][0]["left"][0]["outcome"] == "等回音"  # type: ignore[index]

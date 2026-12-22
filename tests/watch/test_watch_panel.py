from __future__ import annotations

from datetime import date, datetime
import json
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from plugins.ledger.contract import ContentPart, Message, MessagePage, Output
from plugins.ui.contract import PluginUiRpcInvalidRequest
from plugins.watch import panel, patterns as watch_patterns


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


def test_read_panel_counts_and_upcoming_orders_skip_patterns(tmp_path: Path) -> None:
    (tmp_path / "questions.md").write_text(
        "- [2026-12-25][猜] 猜想一条\n- [2026-12-26][查] 足迹一条：去了 5 轮\n",
        encoding="utf-8",
    )
    (tmp_path / "waiting.md").write_text("- [2026-12-23][说] 叫醒主Agent 12-22 08:00「早安」\n", encoding="utf-8")
    (tmp_path / "unseen.md").write_text("- 2026-12-22 #e1 [phone] 未看清\n", encoding="utf-8")
    (tmp_path / "inbox.md").write_text("- [2026-12-22 09:00] #e2 [rss] 标题一\n- [2026-12-22 09:10] #e3 [rss] 标题二\n", encoding="utf-8")
    # 写入一个极大 patterns.md，确认轻量计数与 upcoming 不会把它带入 day
    (tmp_path / "patterns.md").write_text("## P001 极大规律\n- 证据：" + ("甲" * 100_000) + "\n", encoding="utf-8")
    (tmp_path / "WATCH.md").write_text(
        "\n".join([
            "# 值班嘱托",
            "## 叫醒我",
            "- [2026-12-22 09:30] 到点叫我：已过时的今日提醒",
            "- [2026-12-22 12:30] 到点查看：独角鲸续费：检查母鸡是否放开",
            "- [2026-12-22 18:00] 到点提醒：晚上复核，记得顺手看看",
            "- [2026-12-23 12:30] 到点叫我：明天的不算",
            "- [每天 22:45] [长期] 周期提醒不算一次性",
            "## 留意",
            "- [2026-12-22 20:00] 留意分区的不算",
        ]) + "\n",
        encoding="utf-8",
    )

    counts_info = panel.read_panel_counts(tmp_path, date(2026, 12, 22))
    assert counts_info["inbox_count"] == 2
    assert counts_info["counts"] == {
        "guess": 1,
        "try": 0,
        "check": 1,
        "say": 0,
        "change": 0,
        "join": 0,
        "waiting": 1,
        "unseen": 1,
        "total_active": 2,
    }

    upcoming = panel.read_upcoming_orders(tmp_path, date(2026, 12, 22), "09:48")
    assert upcoming == [
        {"at": "2026-12-22 18:00", "title": "晚上复核"},
        {"at": "2026-12-22 12:30", "title": "独角鲸续费"},
    ]


def test_read_panel_file_chunks_full_utf8_beyond_20k_and_checks_revision(tmp_path: Path) -> None:
    # 构造 >150 KiB（远超原 watcher.Files.text 20k 截断）且包含多字节中文与大量 JSON 转义字符的文件
    lines = [f'- [长期] 第 {i:04d} 行："引号" \\ 反斜杠 \\\\ 中文内容测试……\n' for i in range(2600)]
    original = "".join(lines)
    assert len(original) > 60_000
    assert len(original.encode("utf-8")) > 160_000
    (tmp_path / "WATCH.md").write_text(original, encoding="utf-8")

    assembled: list[str] = []
    offset = 0
    revision: str | None = None
    pages = 0
    while True:
        chunk = panel.read_panel_file(tmp_path, "WATCH.md", offset=offset, revision=revision, chunk_bytes=48 * 1024)
        assert panel.json_bytes(chunk) <= panel.RPC_SOFT_BUDGET
        assert chunk["stale"] is False
        revision = str(chunk["revision"])
        assembled.append(str(chunk["text"]))
        pages += 1
        if chunk["next_offset"] is None:
            break
        assert isinstance(chunk["next_offset"], int) and chunk["next_offset"] > offset
        offset = chunk["next_offset"]

    assert pages >= 3
    assert "".join(assembled) == original

    # 并发改写文件后旧 revision 续读必须返回 stale=True
    (tmp_path / "WATCH.md").write_text(original + "- 新增一行\n", encoding="utf-8")
    stale_res = panel.read_panel_file(tmp_path, "WATCH.md", offset=100, revision=revision)
    assert stale_res["stale"] is True
    assert stale_res["next_offset"] == 0

    # 非白名单文件与越界符号链接必须拒绝
    for bad in ("patterns.md", "../secret.md", "journal/2026-12-21.md", ""):
        with pytest.raises(PluginUiRpcInvalidRequest):
            panel.read_panel_file(tmp_path, bad)
    outside = tmp_path.parent / "outside_secret.md"
    outside.write_text("secret", encoding="utf-8")
    (tmp_path / "notes.md").symlink_to(outside)
    with pytest.raises(PluginUiRpcInvalidRequest):
        panel.read_panel_file(tmp_path, "notes.md")


def test_ledger_page_and_pattern_detail_stay_under_budget_with_huge_patterns(tmp_path: Path) -> None:
    blocks = []
    for idx in range(1, 36):
        evidence = ("数据统计与实测记录：" + ("甲乙丙丁" * 15000)) if idx == 1 else ("常规证据" * 200)
        blocks.append(
            f"## P{idx:03d} 行为规律标题 {idx}\n"
            f"- 状态：初步支持\n"
            f"- 类型：行为关联\n"
            f"- 更新：2026-12-21\n"
            f"- 复验：2026-12-28\n"
            f"- 适用：测试范围 {idx}\n"
            f"- 证据：{evidence}\n"
            f"- 可改变的判断：判断影响 {idx}\n"
        )
    huge_doc = "\n".join(blocks)
    assert len(huge_doc.encode("utf-8")) > 250_000
    (tmp_path / "patterns.md").write_text(huge_doc, encoding="utf-8")

    # 账本摘要分页：全部在软预算内，且不含大段 evidence
    seen_ids: list[str] = []
    offset = 0
    while True:
        page = panel.read_ledger_page(tmp_path, date(2026, 12, 22), patterns_offset=offset, patterns_limit=15)
        assert panel.json_bytes(page) <= panel.RPC_SOFT_BUDGET
        patterns_block = page["patterns"]
        assert isinstance(patterns_block, dict)
        assert patterns_block["total"] == 35
        items = patterns_block["items"]
        assert isinstance(items, list)
        for item in items:
            assert "evidence" not in item
            seen_ids.append(str(item["id"]))
        next_off = patterns_block["next_offset"]
        if next_off is None:
            break
        assert isinstance(next_off, int) and next_off > offset
        offset = next_off
    assert seen_ids == [f"P{i:03d}" for i in range(1, 36)]

    # 单条超大 pattern（单条 evidence > 150KB）展开也严格 <= 128 KiB 且标 truncated=True
    big_detail = watch_patterns.read_pattern_detail(huge_doc, "P001", date(2026, 12, 22), max_bytes=panel.RPC_SOFT_BUDGET)
    assert big_detail is not None
    assert big_detail["truncated"] is True
    assert panel.json_bytes(big_detail) <= panel.RPC_SOFT_BUDGET

    normal_detail = watch_patterns.read_pattern_detail(huge_doc, "P002", date(2026, 12, 22), max_bytes=panel.RPC_SOFT_BUDGET)
    assert normal_detail is not None
    assert normal_detail["truncated"] is False
    assert "常规证据" in str(normal_detail["evidence"])
    assert watch_patterns.read_pattern_detail(huge_doc, "P999", date(2026, 12, 22)) is None


def test_build_day_page_handles_normal_and_extreme_days_under_budget() -> None:
    day = date(2026, 12, 21)
    today = date(2026, 12, 22)
    # 1. 复现 12-21 正常规模（55 ticks），不含 files/ledger.patterns 后一次完整返回且远小于 128 KiB
    normal_ticks = [
        {
            "at": f"{i // 3:02d}:{(i % 3) * 15:02d}",
            "verdicts": [{"to": "log_summary", "count": 4, "sources": {"room-camera": 4}, "from_seq": i * 4, "to_seq": i * 4 + 4}],
            "rounds": [{"label": "叫醒", "status": "complete", "session": f"s{i}", "said": "处理完啦", "steps": 3, "left": []}] if i % 5 == 0 else [],
            "failures": [],
            "memory": [],
            "notes": [],
        }
        for i in range(55)
    ]
    normal_res = panel.build_day_page(
        day=day,
        today=today,
        now_hhmm="09:48",
        interval=10,
        ticks=normal_ticks,
        lanes=[{"source": "room-camera", "segments": [{"at": "00:00", "text": "在床", "since": "2026-12-20T23:00:00"}]}],
        talk=[{"at": "10:27", "kind": "push", "text": "提醒一下"}],
        usage={"watcher": {"models": [], "total": {}}, "agent": {"models": [], "total": {}}},
        counts={"guess": 2, "try": 0, "check": 0, "say": 0, "change": 0, "join": 0, "waiting": 0, "unseen": 0, "total_active": 2},
        inbox_count=1,
        upcoming=[],
        loops=[],
        loop_state={"busy": False},
        watch_enabled=True,
    )
    assert normal_res["next_offset"] is None
    assert "files" not in normal_res
    assert panel.json_bytes(normal_res) < 32 * 1024
    assert normal_res["summary"]["verdicts"] == 220  # type: ignore[index]
    assert normal_res["summary"]["rounds"] == 11  # type: ignore[index]

    # 2. 极端大天（大量重型 ticks > 200 KiB）：自动按最新优先分页，每页 <= 128 KiB，可完整遍历
    heavy_ticks = [
        {
            "at": f"{i // 6:02d}:{(i % 6) * 10:02d}",
            "verdicts": [{"id": f"e{i}", "source": "feed", "title": f"事件 {i}", "to": "wake", "why": "理由" * 40}],
            "rounds": [{"label": "巡检", "status": "complete", "session": f"hs{i}", "said": "详细收尾交代" * 180, "steps": 12, "left": []}],
            "failures": [],
            "memory": [],
            "notes": [],
        }
        for i in range(90)
    ]
    collected_ats: list[str] = []
    offset = 0
    pages = 0
    while True:
        page = panel.build_day_page(
            day=day,
            today=today,
            now_hhmm="09:48",
            interval=10,
            ticks=heavy_ticks,
            lanes=[],
            talk=[],
            usage={"watcher": {"models": [], "total": {}}, "agent": {"models": [], "total": {}}},
            counts={"total_active": 0},
            inbox_count=0,
            upcoming=[],
            loops=[],
            loop_state={"busy": False},
            watch_enabled=True,
            offset=offset,
        )
        assert panel.json_bytes(page) <= panel.RPC_SOFT_BUDGET
        assert page["summary"]["rounds"] == 90  # type: ignore[index]
        page_ticks = page["ticks"]
        assert isinstance(page_ticks, list) and len(page_ticks) >= 1
        collected_ats.extend(str(t["at"]) for t in page_ticks)
        pages += 1
        next_off = page["next_offset"]
        if next_off is None:
            break
        assert isinstance(next_off, int) and next_off > offset
        offset = next_off

    assert pages >= 2
    assert sorted(collected_ats) == sorted(str(t["at"]) for t in heavy_ticks)


def test_parse_panel_arg_validation() -> None:
    assert panel.parse_panel_file_name({"name": "WATCH.md"}) == "WATCH.md"
    for bad_name in ("patterns.md", "../WATCH.md", 123, None):
        with pytest.raises(PluginUiRpcInvalidRequest):
            panel.parse_panel_file_name({"name": bad_name})
    assert panel.parse_pattern_id({"id": "P001"}) == "P001"
    for bad_id in ("", "   ", "P" * 70, 123, None):
        with pytest.raises(PluginUiRpcInvalidRequest):
            panel.parse_pattern_id({"id": bad_id})
    assert panel.parse_optional_str({}, "revision") is None
    with pytest.raises(PluginUiRpcInvalidRequest):
        panel.parse_optional_str({"revision": 123}, "revision")


def test_read_round_detail_page_paginates_under_budget() -> None:
    now = datetime(2026, 12, 21, 11, 0, tzinfo=TZ)
    msgs = [
        Message(
            message_id=f"m{i}",
            session_id="s-big",
            seq=i + 1,
            recorded_at=now,
            author="assistant",
            source="programmatic",
            body=Output(parts=(ContentPart(kind="text", value=f"步骤 {i}：" + ("长输出" * 400)),), finish="complete"),
        )
        for i in range(40)
    ]
    reader = _FakeReader(msgs)
    all_steps: list[dict[str, str]] = []
    offset = 0
    pages = 0
    while True:
        page = panel.read_round_detail_page(reader, lambda b: b, lambda _c: None, offset=offset, max_bytes=32 * 1024)  # type: ignore[arg-type]
        assert panel.json_bytes(page) <= 32 * 1024
        steps = page["steps"]
        assert isinstance(steps, list) and len(steps) >= 1
        all_steps.extend(steps)
        pages += 1
        next_off = page["next_offset"]
        if next_off is None:
            break
        assert isinstance(next_off, int) and next_off > offset
        offset = next_off

    assert pages >= 4
    assert len(all_steps) == 40

"""Coverage and cutoff tests for the local policy audit ledger."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

from plugins.watch import loops, runtime, wake
from plugins.watch.events import Event, EventLog, read_day, read_routes

NOW = datetime(2026, 12, 19, 15, 0, tzinfo=UTC)


def item(n: int, source: str, at: datetime = NOW) -> Event:
    return Event(f"e{n}", source, at.isoformat(), "sample", "", "")


def test_arrival_dates_latest_routes_and_unknown(tmp_path: Path) -> None:
    store = EventLog(tmp_path)
    store.append([item(1, "expired")], NOW - timedelta(days=14))
    store.append([item(2, "rare", NOW - timedelta(days=60))], NOW - timedelta(days=13))
    store.append([item(3, "feed"), item(4, "feed")], NOW - timedelta(days=1))
    store.append([item(5, "feed"), item(6, "feed")], NOW)
    logs = tmp_path / "log"
    logs.mkdir()
    (logs / "2026-12-18.md").write_text("- 23:59 #e3 [feed] first → log（m）\n")
    (logs / "2026-12-19.md").write_text(
        "- 00:10 #e2 [rare] delayed → log｜info\n"
        "- 03:11 #e3 [feed] again → wake（m）\n"
        "- 10:02 #e5 [feed] recent → inbox｜理由\n"
        "- 11:03 #e6 [feed] okay → log\n"
        "- 20:00 #e6 [feed] future → wake\n"
        "- 25:99 #e4 [feed] bad → wake\n"
        "- 11:03 #t202612191103_1 [timed] probe → inbox\n"
    )
    report = loops.build_stream_stats(tmp_path, NOW)
    assert "rare 1/1/0/0" in report
    assert "feed 4/1/1/1" in report and "expired" not in report
    assert "来源列完" in report and "近 24 小时事件流共 4 条" in report
    assert set(read_routes(tmp_path, NOW, 14)) == {"e2", "e3", "e5", "e6"}


def test_long_tail_and_bounded_overflow(tmp_path: Path) -> None:
    store = EventLog(tmp_path)
    store.append([item(i, f"source.{i}") for i in range(28)], NOW)
    report = loops.build_stream_stats(tmp_path, NOW)
    assert "source.27 1/0/0/0" in report
    assert "1/14 天" in report
    assert report.count("条（") == 16
    store.append(
        [item(i, "s" * 60 + str(i)) for i in range(30, 130)], NOW - timedelta(days=2)
    )
    report = loops.build_stream_stats(tmp_path, NOW)
    assert "来源未列完" in report and "\n来源列完" not in report
    assert len(report.split("近 24 小时")[0]) < 2200


def test_missing_damaged_and_clipped_are_not_confirmed_absence(tmp_path: Path) -> None:
    empty = loops.build_stream_stats(tmp_path, NOW)
    assert "0/14 天" in empty and "0 条" in empty
    EventLog(tmp_path).append([item(5, "ok")], NOW)
    with (tmp_path / "events/2026-12-19.jsonl").open("a") as f:
        f.write("{\n")
    assert "统计不可用" in loops.build_stream_stats(tmp_path, NOW)
    assert len(read_day(tmp_path, NOW.date())) == 1
    ledger = runtime._fit_loop_context(ledger="x\n" * 3000)["ledger"]
    scene = wake.Scene(NOW, "", "", "", 0, 0, "", "", "", "")
    specs, _ = loops.load_loops(tmp_path, NOW.date())
    spec = next(s for s in specs if s.name == "meta")
    prompt = wake.loop_prompt(scene, spec, ledger=ledger)
    assert "读完整账本" in prompt and "已附完整当前内容" not in prompt
    study = next(s for s in specs if s.name == "study")
    assert "禁止顺手" in wake.loop_prompt(scene, study)

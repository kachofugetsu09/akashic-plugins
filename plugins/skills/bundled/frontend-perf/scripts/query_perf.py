#!/usr/bin/env python3
"""Read-only inspection of Akashic frontend diagnostics. Times are local, durations in ms."""

import argparse
import json
import math
import os
import sqlite3
import time
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime
from pathlib import Path
from statistics import median

DEFAULT_WORKSPACE = "/srv/data/services/akashic/state/workspace"
STAGES = "submit ack first_thinking_rx first_answer_rx react_commit next_frame_est final_rx final_ready"
COSTS = "input_delay processing presentation blocking script forced_style_layout style_layout render icp_ms"


# 回合的 at 指向提交时刻，时间线按快照或终态实际产生时刻排列。
TIMELINE = """
    SELECT *, CASE WHEN kind IN ('turn_view','turn_stall') THEN at+coalesce(duration,0)
                   ELSE at END AS moment FROM perf_events
"""


def stamp(ms: float) -> str:
    return datetime.fromtimestamp(ms / 1000).astimezone().isoformat(timespec="milliseconds")


def slow_pacer(data: dict) -> bool:
    stall = data.get("max_stall_with_backlog_ms")
    return isinstance(stall, (float, int)) and stall >= 200


def slow_commit(data: dict) -> bool:
    first, commit = data.get("first_answer_rx"), data.get("react_commit")
    return isinstance(first, (float, int)) and isinstance(commit, (float, int)) and commit - first >= 250


def diagnosis(data: dict) -> str:
    def ms(key: str) -> float:
        value = data.get(key)
        return value if isinstance(value, (int, float)) else 0

    if data.get("kind") in ("turn_view", "turn_stall"):
        if data.get("reason") == "no_progress":
            return "可见态连续无进展，核对首字等待、工具执行与传输"
        if slow_pacer(data):
            return "放字有积压且停滞，核对同期主线程长帧"
        if slow_commit(data):
            return "首个回答到 React 提交延迟"
        if ms("max_upstream_gap_ms") >= 500:
            return "上游静默或传输间隔长，核对服务端与网络"
        return ""
    if ms("forced_style_layout") >= 30:
        return "强制样式/布局"
    if ms("icp_ms") >= 250:
        return "内容绘制迟，核对异步请求和提交"
    if ms("input_delay") >= 80:
        return "主线程排队"
    if ms("script") >= 50:
        return "脚本执行占时"
    if ms("style_layout") >= 30 or ms("render") >= 80:
        return "渲染/布局占时"
    if ms("presentation") >= 80:
        return "等待绘制，核对 React 提交和长帧"
    return ""


def describe(row: sqlite3.Row) -> str:
    data = json.loads(row["payload"])
    parts = [stamp(row["moment"] if "moment" in row.keys() else row["at"]), row["client"], row["kind"], row["plugin_id"] or "-", row["action"] or ""]
    parts.extend(f"{key}={str(value)[:12]}" for key, value in (
        ("page_id", row["page_id"]), ("turn_id", data.get("turn_id")), ("release", row["release"])
    ) if value)
    if row["duration"] is not None:
        parts.append(f"{row['duration']:g}ms")
    keys = (
        "op_id nested_plugin_id outcome reason slot event_name interaction_id icp_target frame_ids max_frame_ms "
        f"load_ms method status {COSTS} script_source script_plugin_id moduleSha256 sourceCharPosition {STAGES} "
        "max_backlog_chars max_stall_with_backlog_ms max_upstream_gap_ms count delta_count message recent_actions"
    )
    parts.extend(f"{key}={data[key]}" for key in keys.split() if data.get(key) is not None)
    if isinstance(data.get("marks"), dict):
        parts.extend(f"{key}=+{value}" for key, value in data["marks"].items())
    parts.append(diagnosis(data))
    return " ".join(parts).strip()


def print_hist(hist: dict) -> None:
    if hist:
        print("输入框快样本 (8ms 桶)")
    for key, buckets in hist.items():
        n = sum(buckets.values())
        rank = math.ceil(n / 2)
        if not n:
            continue
        ms = 0
        for ms in sorted(buckets):
            rank -= buckets[ms]
            if rank <= 0:
                break
        print(*key, f"n={n} p50={ms} max={max(k for k, v in buckets.items() if v)}", dict(+buckets))


def add_hist(hist: dict, row: sqlite3.Row) -> None:
    key = row["client"], row["plugin_id"] or "-", row["action"] or "-"
    for i, count in enumerate(json.loads(row["payload"])["buckets"]):
        hist[key][8 * i] += count


def timeline(db: sqlite3.Connection, args: argparse.Namespace) -> None:
    if args.command == "op":
        rows = list(db.execute(TIMELINE + " WHERE op_id=? ORDER BY moment", (args.op_id,)))
        if not rows:
            print("无匹配操作")
            return
        print("直接关联")
        for row in rows:
            print(describe(row))
        print("同页同期证据（仅时间重叠）")
        for row in db.execute("""
            WITH spans AS (
                SELECT page_id, min(at) AS start,
                       max(at+max(coalesce(duration,0),coalesce(json_extract(payload,'$.icp_ms'),0))) AS finish
                FROM perf_events WHERE op_id=? GROUP BY page_id
            )
            SELECT e.* FROM perf_events e JOIN spans USING(page_id)
            WHERE e.op_id IS NOT ? AND kind IN ('loaf','interaction','error','query','request','mount','icp')
              AND at<=finish AND at+max(coalesce(duration,0),coalesce(json_extract(payload,'$.icp_ms'),0))>=start
            ORDER BY at LIMIT ?
        """, (args.op_id, args.op_id, max(0, args.limit))):
            print(describe(row))
        return

    end = args.until if args.until is not None else int(time.time() * 1000)
    start = args.since if args.since is not None else end - args.minutes * 60000
    hist = defaultdict(Counter)
    seen = False
    for row in db.execute(TIMELINE + """
        WHERE at<=?
          AND (at+max(coalesce(duration,0),coalesce(json_extract(payload,'$.icp_ms'),0))>=?
               OR (kind='input_hist' AND json_extract(payload,'$.last_at')>=?))
          AND (kind!='interaction' OR duration>=80 OR json_extract(payload,'$.icp_ms')>=250
               OR json_extract(payload,'$.forced_style_layout')>=30 OR json_extract(payload,'$.max_frame_ms')>=150)
          AND (kind!='op' OR action IS NULL OR action NOT IN ('plugin.activate','plugin.render')
               OR json_extract(payload,'$.outcome') IS NOT 'ok'
               OR duration>=CASE action WHEN 'plugin.activate' THEN 100 ELSE 50 END
               OR json_extract(payload,'$.load_ms')>=CASE action WHEN 'plugin.activate' THEN 500 ELSE 50 END)
        ORDER BY moment
    """, (end, start, start)):
        seen = True
        if row["kind"] == "input_hist":
            add_hist(hist, row)
        else:
            print(describe(row))
    print_hist(hist)
    if not seen:
        print("无匹配事件，可用 health 核对上报覆盖。")


def hotspots(db: sqlite3.Connection, args: argparse.Namespace) -> None:
    since = int((time.time() - args.days * 86400) * 1000)
    groups = defaultdict(list)
    hist = defaultdict(Counter)
    examples = defaultdict(list)
    frames = []
    for row in db.execute("""
        SELECT *, coalesce(json_extract(payload,'$.nested_plugin_id'),plugin_id) AS owner
        FROM perf_events WHERE at>=? AND kind!='error'
          AND (? IS NULL OR client=?) AND (? IS NULL OR owner=?)
        ORDER BY duration DESC, at DESC
    """, (since, args.client, args.client, args.plugin, args.plugin)):
        kind = row["kind"]
        if kind == "loaf":
            if len(frames) < 10:
                frames.append(row)
            continue
        if kind == "input_hist":
            add_hist(hist, row)
            continue
        key = (row["client"], str(row["owner"] or "-"), kind, row["action"] or "-")
        data = json.loads(row["payload"])
        duration = row["duration"] or 0
        if kind in ("turn_view", "turn_stall"):
            if kind == "turn_view" and not slow_pacer(data) and not slow_commit(data):
                continue
            show = True
        else:
            outcome = data.get("outcome")
            failed = (kind == "op" and outcome not in (None, "ok", "disposed", "cancelled")) or (
                kind == "query" and outcome in ("failed", "timeout"))
            if kind == "op" and row["action"] == "plugin.activate" and not failed:
                continue
            if row["duration"] is not None:
                groups[key].append(duration)
            if not failed and duration < 500:
                continue
            show = failed or duration >= 1000
        if len(examples[key]) < 3:
            examples[key].append((show, row))

    print("端 / 插件 / 类型 / 动作   n  p50/p75/p95 (ms)")
    for key, values in sorted(groups.items()):
        if key[2] in ("query", "mount", "request") or key[3] in ("plugin.activate", "plugin.render"):
            print(*key, len(values), "仅慢或失败样本")
        elif len(values) >= 30:
            values.sort()
            print(*key, len(values), *(f"{values[math.ceil(len(values)*p)-1]:g}" for p in (.5, .75, .95)))
    print("秒级、重复慢例、失败操作与流式异常")
    remaining = max(0, args.limit)
    for key, items in examples.items():
        repeated = sum(ms >= 500 for ms in groups[key]) >= 2
        for show, row in items:
            if remaining and (show or repeated):
                print(describe(row))
                remaining -= 1
    print_hist(hist)
    print("Top 非交互长帧")
    for row in frames:
        print(describe(row))


def health(db: sqlite3.Connection) -> None:
    summary = db.execute("""
        SELECT (SELECT count(*) FROM perf_events), (SELECT count(*) FROM usage_events),
               (page_count-freelist_count)*page_size, page_count*page_size
        FROM pragma_page_count, pragma_freelist_count, pragma_page_size
    """).fetchone()
    print("perf_events=%d usage_events=%d used_bytes=%d allocated_bytes=%d" % tuple(summary))
    for row in db.execute("""
        SELECT client, release, json_extract(context,'$.host_build'), json_extract(context,'$.chat_build'),
               count(DISTINCT page_id), count(*), max(received_ms)
        FROM perf_events GROUP BY 1,2,3,4
    """):
        print("%s release=%s host=%s chat=%s pages=%d rows=%d last=%s" % (*row[:-1], stamp(row[-1])))
    print("kind", *("%s=%d" % tuple(row) for row in db.execute(
        "SELECT kind,count(*) FROM perf_events GROUP BY kind ORDER BY count(*) DESC"
    )))
    offsets = [row[0] for row in db.execute("""
        SELECT min(received_ms)-sent_wall_ms FROM perf_events WHERE sent_wall_ms IS NOT NULL GROUP BY page_id,sent_wall_ms
    """)]
    if offsets:
        print(f"clock_offset_median_ms={median(offsets):g}（含传输延迟）")
    totals = db.execute("""
        SELECT coalesce(sum(dropped),0), coalesce(sum(failed),0), coalesce(max(queue),0) FROM (
            SELECT max(json_extract(health,'$.dropped')) dropped, max(json_extract(health,'$.send_failed')) failed,
                   max(json_extract(health,'$.queue_len')) queue
            FROM perf_events WHERE health IS NOT NULL GROUP BY page_id
        )
    """).fetchone()
    print("dropped=%d send_failed=%d peak_queue_len=%d" % tuple(totals))


def iso_ms(value: str) -> int:
    return int(datetime.fromisoformat(value).timestamp() * 1000)


def main() -> None:
    default = Path(os.getenv("AKASHIC_WORKSPACE", DEFAULT_WORKSPACE)) / "diagnostics/telemetry.sqlite3"
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=default)
    commands = parser.add_subparsers(dest="command", required=True)
    window = commands.add_parser("window")
    window.add_argument("--minutes", type=float, default=5)
    window.add_argument("--since", type=iso_ms)
    window.add_argument("--until", type=iso_ms)
    op = commands.add_parser("op")
    op.add_argument("op_id")
    op.add_argument("--limit", type=int, default=20)
    hot = commands.add_parser("hotspots")
    hot.add_argument("--days", type=float, default=7)
    hot.add_argument("--limit", type=int, default=20)
    hot.add_argument("--client")
    hot.add_argument("--plugin")
    commands.add_parser("health")
    for command in commands.choices.values():
        command.add_argument("--db", type=Path, default=argparse.SUPPRESS)
    args = parser.parse_args()
    try:
        with closing(sqlite3.connect(args.db.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            if args.command == "health":
                health(db)
            elif args.command == "hotspots":
                hotspots(db, args)
            else:
                timeline(db, args)
    except sqlite3.Error as exc:
        parser.error(f"{args.db}: {exc}")


if __name__ == "__main__":
    main()

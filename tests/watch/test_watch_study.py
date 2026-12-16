"""Watch 跨源行为研究（study）、OS 隔离沙箱、patterns.md 事务与上下文裁剪回归测试。"""
from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import threading
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from plugins.models.contract import (
    CHAT_MODELS,
    MODEL_CATALOG,
    CapabilitySources,
    ChatModelSelection,
    LLMResponse,
    ModelCapabilities,
    ModelDescriptor,
    ModelUsage,
    ToolCall as ModelToolCall,
)
from plugins.watch import loops, panel, study, wake
from plugins.watch.runtime import (
    Runtime,
    _clip_orders,
    _clip_profile,
    _extract_guidance,
)
from plugins.watch.settings import Config
from plugins.watch.watcher import Files

CST = timezone(timedelta(hours=8))


def _base_pattern_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "title": "次日早起约束与入睡相位",
        "status": "初步支持",
        "kind": "时间分布",
        "recheck": "2027-01-05",
        "scope": "夜间作息预判",
        "evidence": "34 夜对照：次日早起中位 02:54 vs 自由日 04:24。",
        "limits": "缺少 12-07 佩戴数据。",
        "counterexample": "12-14 早考前夜仍 04:10 入睡。",
        "alternatives": "补偿心理 vs 社会时差延迟。",
        "impact": "早下班不等于今晚早睡，早场考前需核对真实入睡。",
        "next_check": "连续 5 个无早起约束夜检验中位是否仍在 03:45 后。",
    }
    payload.update(overrides)
    return payload


def test_study_override_shorthand_reasoning_effort_and_review_off_all_schedules(tmp_path: Path) -> None:
    loops_dir = tmp_path / "loops"
    loops_dir.mkdir(parents=True)

    # 1. 工作区简写启用 study（省略正文）：继承内置正文与 high 推理档
    (loops_dir / "study.md").write_text("---\nname: study\nenabled: true\nschedule: every 72h\n---\n", encoding="utf-8")
    specs, warnings = loops.load_loops(tmp_path, date(2026, 12, 16))
    assert not warnings
    by_name = {s.name: s for s in specs}
    assert by_name["study"].enabled is True
    assert by_name["study"].source == "override"
    assert by_name["study"].reasoning_effort == "high"
    assert "实证方法" in by_name["study"].body

    # 2. review_at=off 覆盖全部合法调度类型（manual / every / daily review_at / daily 04:00 / after:custom）
    (loops_dir / "custom.md").write_text(
        "---\nname: custom\nlabel: 前置\nschedule: daily 03:00\nenabled: true\ncontext: [talk]\n---\n前置正文\n",
        encoding="utf-8",
    )
    now = datetime(2026, 12, 16, 10, 0, tzinfo=CST)
    for sched in ("manual", "every 72h", "daily review_at", "daily 04:00", "after:custom"):
        (loops_dir / "study.md").write_text(f"---\nname: study\nenabled: true\nschedule: {sched}\n---\n", encoding="utf-8")
        cur_specs, _ = loops.load_loops(tmp_path, now.date())
        due_off = loops.due_loops(
            cur_specs,
            loop_days={"custom": "2026-12-16"},
            loop_last={"custom": now.isoformat()},
            now=now,
            review_at="off",
        )
        assert all(s.name != "study" for s in due_off), f"study should not auto-run under review_at=off for schedule={sched}"

    # review_at 开启时，every 72h 正常触发
    (loops_dir / "study.md").write_text("---\nname: study\nenabled: true\nschedule: every 72h\n---\n", encoding="utf-8")
    specs_on, _ = loops.load_loops(tmp_path, now.date())
    due_on = loops.due_loops(specs_on, loop_days={}, loop_last={}, now=now, review_at="05:00")
    assert any(s.name == "study" for s in due_on)

    # 3. reasoning_effort: inherit 应清空内置覆写
    (loops_dir / "study.md").write_text("---\nname: study\nenabled: true\nreasoning_effort: inherit\n---\n", encoding="utf-8")
    specs2, warnings2 = loops.load_loops(tmp_path, date(2026, 12, 16))
    assert not warnings2
    assert {s.name: s for s in specs2}["study"].reasoning_effort is None

    # 4. 非法 reasoning_effort 应安全回退内置默认
    (loops_dir / "study.md").write_text("---\nname: study\nenabled: true\nreasoning_effort: ultra_turbo\n---\n", encoding="utf-8")
    specs3, warnings3 = loops.load_loops(tmp_path, date(2026, 12, 16))
    assert warnings3
    assert {s.name: s for s in specs3}["study"].source == "builtin"
    assert {s.name: s for s in specs3}["study"].enabled is False


def test_clip_orders_no_duplicate_on_interleaved_lines_and_over_20k() -> None:
    # 超过 20,000 字符且长短行交错，验证无重复行、不漏留意关键规则
    wake_lines: list[str] = []
    for i in range(150):
        if i % 3 == 1:
            wake_lines.append(f"- [到 2026-12-30] 长提醒 {i}：{'超长待办说明内容文本' * 40}")
        else:
            wake_lines.append(f"- [到 2026-12-30] 短提醒 {i}")
    timing_rule = "- [到 2027-01-15] 开口时机：非紧急内容待递时优先在退游或醒后准备窗核对状态，乘车时不发长文。"
    calib_rule = "- [长期] 测量采信：判断是否清醒优先核对主动手机交互，Fitbit 实时流可能滞后。"
    raw = "# 值班嘱托\n\n## 叫醒我\n" + "\n".join(wake_lines) + "\n\n## 留意\n" + timing_rule + "\n" + calib_rule
    assert len(raw) > 20_000

    clipped = _clip_orders(raw, 4500)
    assert len(clipped) <= 4500
    assert "## 叫醒我" in clipped
    assert "## 留意" in clipped
    assert timing_rule in clipped
    assert calib_rule in clipped
    assert "已按优先级截断" in clipped

    # 确认「叫醒我」节没有任何重复行
    wake_sec = clipped.split("## 留意")[0]
    wake_kept = [ln.strip() for ln in wake_sec.splitlines() if ln.strip().startswith("- ")]
    assert len(wake_kept) == len(set(wake_kept))


def test_clip_profile_over_20k_and_huge_single_line_recent() -> None:
    long_items = "\n".join(f"- **长期条 {i}**：{'非常详细的个人长期背景与设备清单' * 25}" for i in range(60))
    huge_recent_line = "- **超大单行近况**：" + ("12-30 期末闭卷考与系统部署细节记录；" * 300)
    raw = f"---\ndescription: profile\n---\n\n## 长期的\n\n{long_items}\n\n## 这阵子的\n\n{huge_recent_line}\n"
    assert len(raw) > 20_000

    clipped = _clip_profile(raw, 8000)
    assert len(clipped) <= 8000
    assert "## 这阵子的" in clipped
    assert "超大单行近况" in clipped
    assert "长期段已按容量裁剪" in clipped


def test_clip_patterns_prioritizes_disputed_and_due_recheck_entries() -> None:
    entries = []
    for i in range(1, 10):
        entries.append(
            study.PatternEntry(
                id=f"P{i:03d}",
                title=f"常规规律 {i}",
                status="初步支持",
                kind="时间分布",
                updated="2026-12-10",
                recheck="2027-02-01",
                scope="通用场景",
                evidence="常规统计样本与对照组描述。" * 10,
                limits="常规限制。",
                counterexample="少量反例。",
                alternatives="解释A vs 解释B。",
                impact="常规影响说明。",
                next_check="常规复验。",
            )
        )
    entries.append(
        study.PatternEntry(
            id="P010",
            title="排在末尾的受质疑规律",
            status="受质疑",
            kind="测量校准",
            updated="2026-12-15",
            recheck="2026-12-14",
            scope="关键唤醒",
            evidence="新反例冲击原规律。",
            limits="传感器滞后。",
            counterexample="12-15 明显反例。",
            alternatives="滞后 vs 漏记。",
            impact="需立即复核。",
            next_check="优先重算。",
        )
    )
    doc = study.render_patterns_doc(entries)
    assert len(doc) > 2500
    clipped = study.clip_patterns_for_context(doc, 1600, today=date(2026, 12, 16))
    assert len(clipped) <= 1600
    assert "P010" in clipped
    assert "排在末尾的受质疑规律" in clipped


def test_extract_guidance_respects_approved_timing_baseline_and_scene_injection() -> None:
    watch_md = (
        "## 叫醒我\n"
        "- [到 2026-12-30] 叫醒条目\n\n"
        "## 留意\n"
        "- [到 2027-01-10] 常规降噪：忽略水帖\n"
        "- [到 2027-01-15] 开口时机：未批准的并发写入规则。\n"
        "- [长期] 测量采信：起床优先核对手机主动交互。\n"
    )
    approved = ["- [到 2027-01-15] 开口时机：已批准的正式基线规则。"]
    guidance = _extract_guidance(watch_md, approved_timing=approved)
    assert "已批准的正式基线规则" in guidance
    assert "未批准的并发写入规则" not in guidance
    assert "测量采信：起床优先核对手机主动交互。" in guidance
    assert "常规降噪" not in guidance

    scene = wake.Scene(
        now=datetime(2026, 12, 16, 22, 0, tzinfo=CST),
        state="在线",
        talk="（无）",
        stats="",
        inbox=0,
        notes=0,
        channel="akashic",
        chat_id="c1",
        root="/tmp/ws",
        trail="",
        guidance=guidance,
    )
    prompt = wake.digest_prompt(scene, 0)
    assert "当前生效的判断与开口规则" in prompt
    assert "用户明确要求与紧急事项 > 当下新鲜事实 > 已验证历史规律" in prompt
    assert "已批准的正式基线规则" in prompt


def test_commit_pattern_strict_validation_corrupt_doc_id_lifecycle_and_rollback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    watch_root = tmp_path / "watch"
    watch_root.mkdir()
    today = date(2026, 12, 16)

    # 1. 非法日历日期 2027-02-30 被拒绝
    ok_bad_date, err_date, _, _ = study.commit_pattern(
        watch_root, today, _base_pattern_payload(recheck="2027-02-30")
    )
    assert not ok_bad_date and "日历日期" in err_date

    # 2. 损坏/非结构化/自定义头部/重复字段/截断条目的已有文档均拒绝覆盖，原文毫发无损
    for bad_label, bad_doc in (
        ("free_note", "这是用户手写的重要自由笔记，不能被静默清空。\n"),
        ("custom_header", "# 我的自定义标题\n\n> 这是我自己写的说明，不能被覆盖。\n"),
        (
            "dup_field",
            "## P001 重复字段\n状态：候选\n类型：测试\n更新：2026-12-16\n复验：2027-01-01\n"
            "适用：测试\n证据：第一行证据\n证据：第二行证据\n限制：无\n反例：无\n"
            "竞争解释：A vs B\n可改变的判断：无\n下次验证：无\n",
        ),
        ("truncated_entry", "## P001 被截断的半条规律\n状态：候选\n"),
    ):
        (watch_root / "patterns.md").write_text(bad_doc, encoding="utf-8")
        ok_bad, err_bad, _, _ = study.commit_pattern(watch_root, today, _base_pattern_payload())
        assert not ok_bad and "拒绝覆盖" in err_bad, f"{bad_label} should be rejected, got {err_bad}"
        assert (watch_root / "patterns.md").read_text(encoding="utf-8") == bad_doc
    (watch_root / "patterns.md").unlink()

    # 3. 正常提交 P001 + 同日二次修订（不可变证据 -r2）+ P002
    ok1, _, ch1, pid1 = study.commit_pattern(
        watch_root, today, _base_pattern_payload(evidence_summary={"n": 34})
    )
    assert ok1 and pid1 == "P001"
    assert "watch/patterns/evidence/P001-20261216.json" in ch1
    ok1_r2, _, ch1_r2, pid1_r2 = study.commit_pattern(
        watch_root,
        today,
        _base_pattern_payload(pattern_id="P001", status="初步支持", evidence_summary={"n": 36}),
    )
    assert ok1_r2 and pid1_r2 == "P001"
    assert "watch/patterns/evidence/P001-20261216-r2.json" in ch1_r2
    # 旧证据保持不可变，未被覆写
    assert '"n": 34' in (watch_root / "patterns" / "evidence" / "P001-20261216.json").read_text(encoding="utf-8")
    assert '"n": 36' in (watch_root / "patterns" / "evidence" / "P001-20261216-r2.json").read_text(encoding="utf-8")

    ok2, _, _, pid2 = study.commit_pattern(watch_root, today, _base_pattern_payload(title="规律 2"))
    assert ok2 and pid2 == "P002"

    # 4. 重复 ID 文档拒绝覆盖
    dup_doc = (watch_root / "patterns.md").read_text(encoding="utf-8").replace("## P002 ", "## P001 ")
    (watch_root / "patterns.md").write_text(dup_doc, encoding="utf-8")
    ok_dup, err_dup, _, _ = study.commit_pattern(watch_root, today, _base_pattern_payload(title="新条"))
    assert not ok_dup and "拒绝覆盖" in err_dup
    # 恢复原文档
    (watch_root / "patterns.md").write_text(dup_doc.replace("## P001 规律 2", "## P002 规律 2"), encoding="utf-8")

    # 5. 归档 P002 后禁止以 pattern_id=P002 复活或指定未知 ID P999
    ok3, _, ch3, pid3 = study.commit_pattern(
        watch_root, today, _base_pattern_payload(title="规律 3", retire_id="P002", retire_reason="superseded")
    )
    assert ok3 and pid3 == "P003"
    assert "watch/patterns/archive-2026-12.md" in ch3

    ok_revive, err_revive, _, _ = study.commit_pattern(
        watch_root, today, _base_pattern_payload(pattern_id="P002", title="试图复活已归档ID")
    )
    assert not ok_revive and "活跃规律" in err_revive

    ok_unknown, _, _, _ = study.commit_pattern(
        watch_root, today, _base_pattern_payload(pattern_id="P999", title="未知ID")
    )
    assert not ok_unknown

    # 6. 幂等归档检查：同一条目不重复写入
    arch_file = watch_root / "patterns" / "archive-2026-12.md"
    arch_before = arch_file.read_text(encoding="utf-8")
    p002_entry = study.parse_patterns(arch_before)[0]
    arch_after, added = study._prepare_archive_append(arch_before, p002_entry, today, "superseded")
    assert not added and arch_after == arch_before

    # 7. 跨文件事务回滚：模拟写主文件 patterns.md 失败，验证新建的 evidence 与修改的 archive 完整还原
    orig_write_bytes = study._atomic_write_bytes
    orig_patterns_bytes = (watch_root / "patterns.md").read_bytes()
    orig_arch_bytes = arch_file.read_bytes()

    def failing_write_bytes(path: Path, data: bytes) -> None:
        if path.name == "patterns.md":
            raise OSError("simulated disk full on patterns.md")
        orig_write_bytes(path, data)

    monkeypatch.setattr(study, "_atomic_write_bytes", failing_write_bytes)
    ok_fail, err_fail, ch_fail, _ = study.commit_pattern(
        watch_root,
        today,
        _base_pattern_payload(
            title="主文件失败触发回滚",
            retire_id="P003",
            retire_reason="rollback_test",
            evidence_summary={"n": 10},
        ),
    )
    monkeypatch.setattr(study, "_atomic_write_bytes", orig_write_bytes)
    assert not ok_fail and "回滚" in err_fail and ch_fail == []
    assert (watch_root / "patterns.md").read_bytes() == orig_patterns_bytes
    assert arch_file.read_bytes() == orig_arch_bytes
    assert not (watch_root / "patterns" / "evidence" / "P004-20261216.json").exists()
    assert not (watch_root / study.PATTERNS_TXN_FILE).exists()

    # 7b. 回滚阶段本身失败：诚实报错、保留事务日志冻结覆盖，并在故障恢复后自动回滚清理
    fail_rollback = True
    main_write_failed = False

    def failing_main_and_rb_bytes(path: Path, data: bytes) -> None:
        nonlocal main_write_failed
        if path.name == "patterns.md":
            main_write_failed = True
            raise OSError("disk full on main")
        if fail_rollback and main_write_failed and path.name.startswith("archive-"):
            raise OSError("rollback write blocked")
        orig_write_bytes(path, data)

    monkeypatch.setattr(study, "_atomic_write_bytes", failing_main_and_rb_bytes)
    ok_rb_fail, err_rb_fail, _, _ = study.commit_pattern(
        watch_root,
        today,
        _base_pattern_payload(title="回滚也失败", retire_id="P003", retire_reason="rb_fail"),
    )
    assert not ok_rb_fail and "回滚未完成" in err_rb_fail and "冻结" in err_rb_fail
    assert (watch_root / study.PATTERNS_TXN_FILE).is_file()

    # 故障尚未解除时，后续任何提交必须被事务恢复拦截，绝不覆盖不一致状态
    ok_frozen, err_frozen, _, _ = study.commit_pattern(watch_root, today, _base_pattern_payload(title="冻结期提交"))
    assert not ok_frozen and "冻结覆盖" in err_frozen

    # 故障解除后，自动回滚清理未决事务并成功提交
    fail_rollback = False
    monkeypatch.setattr(study, "_atomic_write_bytes", orig_write_bytes)
    ok_rec, _, _, pid_rec = study.commit_pattern(watch_root, today, _base_pattern_payload(title="恢复后提交"))
    assert ok_rec and pid_rec == "P004"
    assert not (watch_root / study.PATTERNS_TXN_FILE).exists()

    # 7c. 归档损坏（非 UTF-8）时拒绝分配新 ID，避免复用历史编号
    bad_arch = watch_root / "patterns" / "archive-2026-01.md"
    bad_arch.write_bytes(b"\xff\xfe\x00corrupt-archive")
    ok_bad_arch, err_bad_arch, _, _ = study.commit_pattern(watch_root, today, _base_pattern_payload(title="归档坏"))
    assert not ok_bad_arch and "不可读" in err_bad_arch
    bad_arch.unlink()

    # 8. 90 天清理保护仍被活跃规律引用的底表，且不误删非系统命名文件
    ev_dir = watch_root / "patterns" / "evidence"
    old_unreferenced = ev_dir / "P999-20260101.json"
    old_unreferenced.write_text("{}", encoding="utf-8")
    custom_note = ev_dir / "manual-20260101.json"
    custom_note.write_text("{}", encoding="utf-8")
    # 把时间推进至 2027-06-01：清理超期且未被引用的 P999 与旧版 P001，保护当前引用的 -r2 与非系统命名文件
    removed = study.prune_old_evidence(
        watch_root,
        date(2027, 6, 1),
        protected_refs=["patterns/evidence/P001-20261216-r2.json"],
    )
    assert removed == 2
    assert not old_unreferenced.exists()
    assert not (ev_dir / "P001-20261216.json").exists()
    assert (ev_dir / "P001-20261216-r2.json").exists()
    assert custom_note.exists()


def test_study_python_real_os_sandbox_wal_snapshot_and_fail_closed(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    (ws / "watch" / "timeline").mkdir(parents=True)
    (ws / "memory" / "topics").mkdir(parents=True)
    (ws / "plugin-data" / "sample").mkdir(parents=True)
    (ws / "watch" / "timeline" / "2026-12.md").write_text("- 12-16 09:00 起床\n", encoding="utf-8")
    # 同一白名单目录内放置含敏感关键词的文件，验证逐文件授权而非目录递归授权
    (ws / "watch" / "timeline" / "feishu_secret.md").write_text("TOP_SECRET_FEISHU\n", encoding="utf-8")
    (ws / "memory" / "VEDA.md").write_text("SECRET_PERSONA\n", encoding="utf-8")
    (ws / "sessions.db").write_bytes(b"PRIVATE_SESSIONS_DATA")
    (ws / ".plugin-credentials").write_text("TOP_SECRET_TOKEN\n", encoding="utf-8")

    # 活跃 WAL 数据库：保持写入连接打开且 WAL 未 checkpoint，验证快照一致性读取
    db_path = ws / "plugin-data" / "sample" / "events.sqlite3"
    writer_conn = sqlite3.connect(db_path)
    writer_conn.execute("PRAGMA journal_mode=WAL")
    writer_conn.execute("CREATE TABLE t (k TEXT, v INT)")
    writer_conn.executemany("INSERT INTO t VALUES (?, ?)", [("a", 10), ("b", 20)])
    writer_conn.commit()
    assert (db_path.parent / "events.sqlite3-wal").is_file()

    try:
        ok_sandbox, reason = study.probe_python_sandbox()
        if ok_sandbox:
            assert "+seccomp" in reason
            # 1. 白名单读取 + 活跃 WAL 一致性快照 + 普通 str.replace / datetime.replace 不误伤
            out = study._study_python(
                ws,
                "import datetime, pathlib, sqlite3\n"
                "c = sqlite3.connect(pathlib.Path(WORKSPACE) / 'plugin-data/sample/events.sqlite3')\n"
                "s = c.execute('SELECT SUM(v) FROM t').fetchone()[0]\n"
                "tl = (pathlib.Path(WORKSPACE) / 'watch/timeline/2026-12.md').read_text().strip()\n"
                "dt = datetime.datetime(2026, 12, 16, 9, 0).replace(minute=30)\n"
                "txt = 'a_b'.replace('_', '-')\n"
                "print(f'sum={s} dt={dt.strftime(\"%H:%M\")} txt={txt} tl={tl}')\n",
            )
            assert "sum=30 dt=09:30 txt=a-b tl=- 12-16 09:00 起床" in out

            # 2. 内核（Landlock + seccomp-bpf + unshare）阻断敏感文件、元数据修改、派生进程、写盘与联网
            for label, snippet in [
                ("same_dir_secret", "open(WORKSPACE + '/watch/timeline/feishu_secret.md').read(4)"),
                ("sessions.db", "open(WORKSPACE + '/sessions.db', 'rb').read(4)"),
                ("VEDA.md", "open(WORKSPACE + '/memory/VEDA.md').read(4)"),
                ("creds", "open(WORKSPACE + '/.plugin-credentials').read(4)"),
                ("raw_db_open", "open(WORKSPACE + '/plugin-data/sample/events.sqlite3', 'rb').read(4)"),
                ("write", "open(WORKSPACE + '/watch/timeline/pwn.txt', 'w').write('x')"),
                ("os_open_write", "import os; os.open('/tmp/pwn_study.txt', os.O_CREAT | os.O_WRONLY)"),
                ("chmod", "import os; os.chmod(WORKSPACE + '/watch/timeline/2026-12.md', 0o444)"),
                ("utime", "import os; os.utime(WORKSPACE + '/watch/timeline/2026-12.md', None)"),
                ("fork", "import os; os.fork()"),
                ("sql_write", "import sqlite3; c=sqlite3.connect(WORKSPACE+'/plugin-data/sample/events.sqlite3'); c.execute('DELETE FROM t')"),
                ("net_socket", "import socket; socket.socket()"),
                ("exec", "import subprocess; subprocess.run(['/bin/sh', '-c', 'echo hi'])"),
            ]:
                res = study._study_python(ws, snippet)
                assert res.startswith("ERROR"), f"{label} should be blocked by kernel sandbox, got: {res}"

            # 3. 狂印海量输出时有界捕获并中止，长度严格 <= max_chars
            flood = study._study_python(ws, "for _ in range(50000): print('X' * 100)", max_chars=400)
            assert len(flood) <= 400
            assert "truncated" in flood
        else:
            res = study._study_python(ws, "print(1)")
            assert res.startswith("ERROR") and "OS 级隔离" in res, reason
    finally:
        writer_conn.close()

    # 4. Fail-closed 行为在 run_study 中直接移除 study_python 工具并拒绝显式调用
    seen_tools: list[list[str]] = []

    async def fake_complete(messages: Any, tools: Any, max_out: int) -> study.StudyReply:
        names = [t["function"]["name"] for t in tools]
        seen_tools.append(names)
        if len(seen_tools) == 1:
            assert "study_python" not in names
            return study.StudyReply(
                "",
                (study.StudyCall("c1", "study_python", {"code": "print(1)"}),),
                usage=ModelUsage(input_tokens=100, output_tokens=20),
            )
        assert any("已关闭 study_python" in str(m.get("content", "")) for m in messages if m.get("role") == "tool")
        return study.StudyReply(
            "",
            (study.StudyCall("c2", "finish_study", {"outcome": "inconclusive", "summary": "无隔离故收口"}),),
            usage=ModelUsage(input_tokens=120, output_tokens=20),
        )

    res_fc = asyncio.run(
        study.run_study(
            watch_root=ws / "watch",
            now=datetime(2026, 12, 16, 23, 0, tzinfo=CST),
            system_prompt="sys",
            user_prompt="usr",
            complete=fake_complete,
            python_sandbox_probe=lambda: (False, "forced off"),
        )
    )
    assert res_fc.status == "complete" and res_fc.outcome == "inconclusive"


def test_run_study_hard_token_budget_missing_usage_multi_tool_and_bounded_read(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    watch_root = ws / "watch"
    (watch_root / "journal").mkdir(parents=True)
    (watch_root / "journal" / "2026-12-16.md").write_text("\n".join(f"- 09:{i:02d} " + ("内容" * 60) for i in range(60)), encoding="utf-8")
    # 构造 1.5 MiB 无换行超长单行，验证 _study_read 严格有界不一次性读爆
    (watch_root / "journal" / "giant-line.md").write_bytes(b"A" * (1536 * 1024))
    now = datetime(2026, 12, 16, 23, 0, tzinfo=CST)

    giant_out = study._study_read(ws, "watch/journal/giant-line.md", offset=0, limit=10, max_chars=300)
    assert len(giant_out) <= 300
    assert "giant-line.md" in giant_out

    # 1a. 首步预计输入超额直接硬拦截（0 次模型调用）
    called_0 = 0

    async def should_not_be_called(messages: Any, tools: Any, max_out: int) -> study.StudyReply:
        nonlocal called_0
        called_0 += 1
        return study.StudyReply("", ())

    res0 = asyncio.run(
        study.run_study(
            watch_root=watch_root,
            now=now,
            system_prompt="sys",
            user_prompt="中文测试提示词" * 400,
            complete=should_not_be_called,
            budget=study.StudyBudget(max_model_calls=14, max_input_tokens=500),
            python_sandbox_probe=lambda: (False, "off"),
        )
    )
    assert res0.status == "budget_exhausted"
    assert res0.stop_reason == "input_token_budget"
    assert called_0 == 0 and res0.model_calls == 0

    # 1b. 连续每次报告 1800 token、预算 2500：第 1 次后因实测下界约束在发第 2 次前硬停（input_tokens <= 2500）
    calls_1 = 0

    async def loop_invalid(messages: Any, tools: Any, max_out: int) -> study.StudyReply:
        nonlocal calls_1
        calls_1 += 1
        return study.StudyReply(
            "",
            (study.StudyCall(f"s{calls_1}", "submit_pattern", {"title": "缺字段"}),),
            usage=ModelUsage(input_tokens=1800, output_tokens=50),
        )

    res1 = asyncio.run(
        study.run_study(
            watch_root=watch_root,
            now=now,
            system_prompt="sys",
            user_prompt="usr",
            complete=loop_invalid,
            budget=study.StudyBudget(max_model_calls=14, max_input_tokens=2500),
            python_sandbox_probe=lambda: (False, "off"),
        )
    )
    assert res1.status == "budget_exhausted"
    assert res1.stop_reason == "input_token_budget"
    assert res1.model_calls == 1 and res1.input_tokens == 1800

    # 1c. 实际 usage 超额（报告 2000 > 预算 1000）且返回合法 submit_pattern：严禁执行提交
    async def over_usage_submit(messages: Any, tools: Any, max_out: int) -> study.StudyReply:
        return study.StudyReply(
            "",
            (study.StudyCall("s_over", "submit_pattern", _base_pattern_payload()),),
            usage=ModelUsage(input_tokens=2000, output_tokens=80),
        )

    res1c = asyncio.run(
        study.run_study(
            watch_root=watch_root,
            now=now,
            system_prompt="sys",
            user_prompt="usr",
            complete=over_usage_submit,
            budget=study.StudyBudget(max_model_calls=14, max_input_tokens=1500),
            python_sandbox_probe=lambda: (False, "off"),
        )
    )
    assert res1c.status == "budget_exhausted"
    assert res1c.stop_reason == "input_token_budget"
    assert not (watch_root / "patterns.md").exists()

    # 2. usage 字段为 None 时保守估算而非记为 0
    async def missing_usage(messages: Any, tools: Any, max_out: int) -> study.StudyReply:
        return study.StudyReply(
            "",
            (study.StudyCall("f1", "finish_study", {"outcome": "no_change", "summary": "ok"}),),
            usage=ModelUsage(input_tokens=None, output_tokens=None),
        )

    res2 = asyncio.run(
        study.run_study(
            watch_root=watch_root,
            now=now,
            system_prompt="sys",
            user_prompt="usr",
            complete=missing_usage,
            python_sandbox_probe=lambda: (False, "off"),
        )
    )
    assert res2.input_tokens > 0 and res2.output_tokens > 0

    # 3. 单轮 8 个并发 study_read：不过滤 ERROR 消息，全部 8 条 tool 回复总长度严格 <= 1200、单条 <= 500
    captured_tool_msgs: list[str] = []

    async def burst_reads(messages: Any, tools: Any, max_out: int) -> study.StudyReply:
        tool_msgs = [str(m["content"]) for m in messages if m.get("role") == "tool"]
        if not tool_msgs:
            calls = tuple(
                study.StudyCall(f"r{i}", "study_read", {"path": "watch/journal/2026-12-16.md", "offset": 0, "limit": 50})
                for i in range(8)
            )
            return study.StudyReply("", calls, usage=ModelUsage(input_tokens=500, output_tokens=100))
        captured_tool_msgs.extend(tool_msgs)
        return study.StudyReply(
            "",
            (study.StudyCall("f2", "finish_study", {"outcome": "no_change", "summary": "done"}),),
            usage=ModelUsage(input_tokens=800, output_tokens=40),
        )

    res3 = asyncio.run(
        study.run_study(
            watch_root=watch_root,
            now=now,
            system_prompt="sys",
            user_prompt="usr",
            complete=burst_reads,
            budget=study.StudyBudget(max_tool_output_chars=500, max_total_tool_chars=1200),
            python_sandbox_probe=lambda: (False, "off"),
        )
    )
    assert res3.status == "complete"
    assert len(captured_tool_msgs) == 8
    assert all(len(m) <= 500 for m in captured_tool_msgs)
    assert sum(len(m) for m in captured_tool_msgs) <= 1200


def test_run_study_wall_deadline_commit_critical_section_and_model_timeout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    watch_root = tmp_path / "ws" / "watch"
    watch_root.mkdir(parents=True)
    now = datetime(2026, 12, 16, 23, 0, tzinfo=CST)

    # 1. 非提交阶段墙钟硬上限：40ms 墙钟、查询耗时 100ms 且同批紧跟 finish_study，必须判 timeout 而非 complete
    def slow_read(*args: Any, **kwargs: Any) -> str:
        threading.Event().wait(0.10)
        return "ok"

    monkeypatch.setattr(study, "_study_read", slow_read)

    async def read_then_finish(messages: Any, tools: Any, max_out: int) -> study.StudyReply:
        return study.StudyReply(
            "",
            (
                study.StudyCall("r1", "study_read", {"path": "watch/notes.md"}),
                study.StudyCall("f1", "finish_study", {"outcome": "no_change", "summary": "should not reach"}),
            ),
            usage=ModelUsage(input_tokens=200, output_tokens=40),
        )

    res_wall = asyncio.run(
        study.run_study(
            watch_root=watch_root,
            now=now,
            system_prompt="sys",
            user_prompt="usr",
            complete=read_then_finish,
            budget=study.StudyBudget(max_wall_seconds=0.04),
            python_sandbox_probe=lambda: (False, "off"),
        )
    )
    assert res_wall.status == "timeout"
    assert res_wall.stop_reason == "wall_timeout"

    # 1b. 沙箱探测本身耗时超过墙钟上限时也直接返回 timeout
    def slow_probe() -> tuple[bool, str]:
        threading.Event().wait(0.06)
        return False, "slow"

    res_probe_to = asyncio.run(
        study.run_study(
            watch_root=watch_root,
            now=now,
            system_prompt="sys",
            user_prompt="usr",
            complete=read_then_finish,
            budget=study.StudyBudget(max_wall_seconds=0.02),
            python_sandbox_probe=slow_probe,
        )
    )
    assert res_probe_to.status == "timeout" and res_probe_to.stop_reason == "wall_timeout"

    # 2. 提交临界区跨越 max_wall_seconds：必须等待提交完成并如实回报 updated 与 changed_files
    orig_commit = study.commit_pattern
    gate = threading.Event()

    def slow_commit(root: Path, today: date, payload: Any) -> tuple[bool, str, list[str], str]:
        gate.wait(0.12)
        return orig_commit(root, today, payload)

    monkeypatch.setattr(study, "commit_pattern", slow_commit)

    async def submit_once(messages: Any, tools: Any, max_out: int) -> study.StudyReply:
        return study.StudyReply(
            "",
            (study.StudyCall("s1", "submit_pattern", _base_pattern_payload()),),
            usage=ModelUsage(input_tokens=200, output_tokens=80),
        )

    res_commit = asyncio.run(
        study.run_study(
            watch_root=watch_root,
            now=now,
            system_prompt="sys",
            user_prompt="usr",
            complete=submit_once,
            budget=study.StudyBudget(max_wall_seconds=0.08),
            python_sandbox_probe=lambda: (False, "off"),
        )
    )
    monkeypatch.setattr(study, "commit_pattern", orig_commit)
    assert res_commit.status == "complete"
    assert res_commit.outcome == "updated"
    assert "watch/patterns.md" in res_commit.changed_files
    assert (watch_root / "patterns.md").is_file()

    # 3. 单次模型请求超时与整轮 300s 墙钟超时严格区分
    async def instant_timeout(messages: Any, tools: Any, max_out: int) -> study.StudyReply:
        raise TimeoutError("single call timed out")

    res_to = asyncio.run(
        study.run_study(
            watch_root=watch_root,
            now=now,
            system_prompt="sys",
            user_prompt="usr",
            complete=instant_timeout,
            budget=study.StudyBudget(max_wall_seconds=300.0, model_call_timeout_seconds=180.0),
            python_sandbox_probe=lambda: (False, "off"),
        )
    )
    assert res_to.status == "timeout"
    assert res_to.stop_reason == "model_call_timeout"
    assert "单次模型请求超时" in res_to.summary


def test_runtime_execute_study_cancel_consistency_path_bounds_and_real_descriptor_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = tmp_path / "ws"
    (ws / "watch" / "loops").mkdir(parents=True)
    (ws / "memory" / "topics").mkdir(parents=True)
    (ws / "memory" / "topics" / "user.md").write_text("## 长期的\n- 测试画像\n", encoding="utf-8")
    # 超过 25,000 字符的 WATCH.md，验证 Files.read_bounded 既守住路径边界又不切丢末尾开口规则
    big_watch = "## 叫醒我\n" + ("\n".join(f"- [到 2026-12-30] 长提醒 {i}：" + ("x" * 200) for i in range(120))) + "\n\n## 留意\n- [长期] 开口时机：末尾规则必须可见。\n"
    assert len(big_watch) > 25_000
    (ws / "watch" / "WATCH.md").write_text(big_watch, encoding="utf-8")
    outside_secret = tmp_path / "outside_secret.txt"
    outside_secret.write_text("OUTSIDE_WORKSPACE_SECRET", encoding="utf-8")
    (ws / "watch" / "loops" / "study.md").write_text("---\nname: study\nenabled: true\nschedule: every 72h\n---\n", encoding="utf-8")
    # 停用其余四环，验证即使 study 启用了 every 72h，validate_run_target("loops") 与 _kick("loops") 都不执行 study
    for other in ("curate", "explore", "memory", "meta"):
        (ws / "watch" / "loops" / f"{other}.md").write_text(f"---\nname: {other}\nenabled: false\n---\n", encoding="utf-8")

    # 校验 Files.read_bounded 路径边界与 >25k 全文读取
    files_guard = Files(ws, ("memory", "watch"))
    assert files_guard.read_bounded("../outside_secret.txt") is None
    assert "末尾规则必须可见" in (files_guard.read_bounded("watch/WATCH.md") or "")

    class _FakeCatalog:
        def __init__(self, allow_high: bool, empty_caps: bool = False) -> None:
            self.allow_high = allow_high
            self.empty_caps = empty_caps

        def snapshot(self) -> Any:
            if self.empty_caps:
                # 使用真实 ModelDescriptor 与 ModelCapabilities 结构
                models = (
                    ModelDescriptor(
                        model_id="m-default",
                        connection_id="c1",
                        kind="chat",
                        model="test-chat",
                        default_reasoning_effort=None,
                        capabilities=ModelCapabilities(supported_reasoning_efforts=()),
                        capability_sources=CapabilitySources(),
                        availability="available",
                    ),
                )
            else:
                models = ()
            return SimpleNamespace(role_bindings={"default": "m-default"}, models=models)

        def validate_chat_selection(self, sel: ChatModelSelection) -> ChatModelSelection:
            if not self.allow_high and sel.reasoning_effort == "high":
                raise ValueError("unsupported effort")
            return sel

    captured_effort: list[str | None] = []

    class _FakeChatModels:
        async def resolve(self, use: Any, choice: Any) -> ChatModelSelection:
            return ChatModelSelection()

        @asynccontextmanager
        async def independent_execution(
            self, *, model_id: str | None = None, reasoning_effort: str | None = None
        ) -> AsyncIterator[Any]:
            captured_effort.append(reasoning_effort)

            class _Chat:
                descriptor = SimpleNamespace(model=model_id or "default", reasoning_effort=reasoning_effort or "medium")

                async def complete(self, req: Any) -> LLMResponse:
                    return LLMResponse(
                        content="",
                        tool_calls=(
                            ModelToolCall(
                                id="s1",
                                name="submit_pattern",
                                arguments=_base_pattern_payload(title="工作日准备压缩"),
                            ),
                        ),
                        usage=ModelUsage(input_tokens=1500, output_tokens=200),
                    )

            yield SimpleNamespace(chat=lambda: _Chat())

    from plugins.ledger.contract import MESSAGE_CATALOG, MessagePage

    class _FakeCatalogMsg:
        def reader(self, key: str) -> Any:
            empty = MessagePage(messages=(), attachments={}, bindings={}, through_seq=0, has_more=False)
            return SimpleNamespace(page=lambda **kw: empty, read_tail=lambda **kw: empty)

    services: dict[Any, Any] = {
        MODEL_CATALOG: _FakeCatalog(allow_high=True),
        CHAT_MODELS: _FakeChatModels(),
        MESSAGE_CATALOG: _FakeCatalogMsg(),
    }

    class _FakeCtx:
        workspace = ws
        data_root = tmp_path / "data"
        runtime = SimpleNamespace(workspace=ws)

        def workspace_root(self, name: str) -> Path:
            p = ws / name
            p.mkdir(parents=True, exist_ok=True)
            return p

        def require(self, key: Any) -> Any:
            return services[key]

        def report_incident(self, *args: Any, **kwargs: Any) -> None:
            return None

    (tmp_path / "data").mkdir(parents=True)
    rt = Runtime(_FakeCtx(), Config(target="akashic:c1"), watch_enabled=True)  # type: ignore[arg-type]
    now = datetime(2026, 12, 16, 23, 30, tzinfo=CST)

    # 1. 真正验证 validate_run_target("loops") 与 _kick("loops") 均排除 study
    target, err = asyncio.run(rt.validate_run_target("loops", now))
    assert target is None and err is not None
    asyncio.run(rt._kick("loops"))
    assert captured_effort == []
    assert not (rt.root / "patterns.md").exists()

    # 2. 重复外部取消下的提交与持久化账本一致性：在 commit_pattern 阻塞期间连续 cancel 两次
    entered_commit = threading.Event()
    release_commit = threading.Event()
    commit_finished = threading.Event()
    orig_commit = study.commit_pattern

    def controlled_commit(root: Path, today: date, payload: Any) -> tuple[bool, str, list[str], str]:
        entered_commit.set()
        release_commit.wait(2.0)
        res = orig_commit(root, today, payload)
        commit_finished.set()
        return res

    monkeypatch.setattr(study, "commit_pattern", controlled_commit)

    async def _run_double_cancel() -> None:
        specs_c, warnings_c = loops.load_loops(rt.root, now.date())
        study_spec_c = next(s for s in specs_c if s.name == "study")
        task = asyncio.create_task(rt._execute_loop(now, study_spec_c, [], specs_c, warnings_c, manual=True, run_id="r-cancel"))
        while not entered_commit.is_set():
            await asyncio.sleep(0.01)
        # 连续两次外部取消：任务绝不能在提交线程完成前退出
        task.cancel()
        await asyncio.sleep(0.02)
        assert not task.done()
        task.cancel()
        await asyncio.sleep(0.02)
        assert not task.done()
        release_commit.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert commit_finished.is_set()

    asyncio.run(_run_double_cancel())
    monkeypatch.setattr(study, "commit_pattern", orig_commit)

    assert captured_effort == ["high"]
    assert (rt.root / "patterns.md").is_file()
    run_entry = rt.state.loop_runs["study"][-1]
    assert run_entry["effective"] is True
    assert run_entry["outcome"] == "updated"
    assert run_entry["stop_reason"] == "submitted_on_cancel"
    assert run_entry["pattern_ids"] == ["P001"]
    assert (rt.root / "loop_ledger.md").is_file()
    assert (tmp_path / "data" / "state.json").is_file()

    ledger = panel.read_ledger(rt.root, now.date())
    p_data = ledger["patterns"]
    assert isinstance(p_data, dict)
    assert p_data["total"] == 1
    assert p_data["items"][0]["id"] == "P001"

    # 3. 真实 ModelDescriptor 能力列表为空或不支持 high 时均安全回退基础配置
    specs, _ = loops.load_loops(rt.root, now.date())
    study_spec = next(s for s in specs if s.name == "study")
    services[MODEL_CATALOG] = _FakeCatalog(allow_high=False)
    sel_fb, eff_fb = asyncio.run(rt._resolve_loop_model(study_spec))
    assert sel_fb.reasoning_effort is None and eff_fb is None

    services[MODEL_CATALOG] = _FakeCatalog(allow_high=True, empty_caps=True)
    sel_empty, eff_empty = asyncio.run(rt._resolve_loop_model(study_spec))
    assert sel_empty.reasoning_effort is None and eff_empty is None


def test_txn_v2_target_boundaries_and_manual_edit_freeze(tmp_path: Path) -> None:
    import base64
    import hashlib

    watch_root = tmp_path / "watch"
    watch_root.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("KEEP_OUTSIDE", encoding="utf-8")
    watch_md = watch_root / "WATCH.md"
    watch_md.write_text("KEEP_WATCH_MD", encoding="utf-8")
    today = date(2026, 12, 16)

    # 1. 越界路径（绝对路径、../、非白名单 WATCH.md、旧版格式）全部冻结且绝不改写目标
    bad_txns: list[dict[str, Any]] = [
        {"target_doc_sha256": "a" * 64, "backups": [{"path": str(outside), "b64": None}]},
        {
            "version": 2,
            "entries": [
                {"rel": str(outside), "before_sha256": None, "after_sha256": "a" * 64, "before_b64": None},
                {"rel": "patterns.md", "before_sha256": None, "after_sha256": "b" * 64, "before_b64": None},
            ],
        },
        {
            "version": 2,
            "entries": [
                {"rel": "../outside.txt", "before_sha256": None, "after_sha256": "a" * 64, "before_b64": None},
                {"rel": "patterns.md", "before_sha256": None, "after_sha256": "b" * 64, "before_b64": None},
            ],
        },
        {
            "version": 2,
            "entries": [
                {"rel": "WATCH.md", "before_sha256": None, "after_sha256": "a" * 64, "before_b64": None},
                {"rel": "patterns.md", "before_sha256": None, "after_sha256": "b" * 64, "before_b64": None},
            ],
        },
    ]
    for payload in bad_txns:
        (watch_root / study.PATTERNS_TXN_FILE).write_text(json.dumps(payload), encoding="utf-8")
        ok, err, _, _ = study.commit_pattern(watch_root, today, _base_pattern_payload())
        assert not ok and "冻结" in err
        assert outside.read_text(encoding="utf-8") == "KEEP_OUTSIDE"
        assert watch_md.read_text(encoding="utf-8") == "KEEP_WATCH_MD"
    (watch_root / study.PATTERNS_TXN_FILE).unlink()

    # 2. 遗留合法事务后发生人工编辑（第三种状态）必须冻结恢复，绝不覆盖人工内容
    ok1, _, _, _ = study.commit_pattern(watch_root, today, _base_pattern_payload(title="初始规律"))
    assert ok1
    orig_bytes = (watch_root / "patterns.md").read_bytes()
    orig_sha = hashlib.sha256(orig_bytes).hexdigest()
    target_sha = hashlib.sha256(b"simulated_after_doc").hexdigest()
    txn_v2 = {
        "version": 2,
        "entries": [
            {
                "rel": "patterns.md",
                "before_sha256": orig_sha,
                "after_sha256": target_sha,
                "before_b64": base64.b64encode(orig_bytes).decode("ascii"),
            }
        ],
    }
    (watch_root / study.PATTERNS_TXN_FILE).write_text(json.dumps(txn_v2), encoding="utf-8")
    manual_edit = "# 人工临时修改\n绝不能被事务恢复静默覆盖。\n"
    (watch_root / "patterns.md").write_text(manual_edit, encoding="utf-8")
    ok_manual, err_manual, _, _ = study.commit_pattern(watch_root, today, _base_pattern_payload(title="新提交"))
    assert not ok_manual and "第三种状态" in err_manual and "冻结" in err_manual
    assert (watch_root / "patterns.md").read_text(encoding="utf-8") == manual_edit

    # 3. 全部文件已落盘处于 after 态时可干净前滚清理事务日志
    (watch_root / "patterns.md").write_bytes(orig_bytes)
    after_txn = {
        "version": 2,
        "entries": [
            {
                "rel": "patterns.md",
                "before_sha256": None,
                "after_sha256": orig_sha,
                "before_b64": None,
            }
        ],
    }
    (watch_root / study.PATTERNS_TXN_FILE).write_text(json.dumps(after_txn), encoding="utf-8")
    ok_rf, _, _, pid_rf = study.commit_pattern(watch_root, today, _base_pattern_payload(title="前滚后新增"))
    assert ok_rf and pid_rf == "P002"
    assert not (watch_root / study.PATTERNS_TXN_FILE).exists()


def test_authorized_root_symlink_escape_and_snapshot_budget_and_locked_backup(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    outside_dir = tmp_path / "outside_dir"
    outside_dir.mkdir()
    (outside_dir / "MEMORY.md").write_text("SECRET_MEMORY", encoding="utf-8")
    (outside_dir / "WATCH.md").write_text("## 留意\n- 开口时机：外部规则\n", encoding="utf-8")
    os.symlink(outside_dir, ws / "memory")
    os.symlink(outside_dir, ws / "watch")

    # 1. Files、_build_readonly_whitelist、_study_read 均拦截符号链接逃逸的授权根目录
    files_guard = Files(ws, ("memory", "watch"))
    assert files_guard.read_bounded("watch/WATCH.md") is None
    assert files_guard.scan_timing_rules("watch/WATCH.md") is None
    _, ws_dirs, ro_files, _ = study._build_readonly_whitelist(ws)
    assert not any("outside_dir" in p for p in ws_dirs + ro_files)
    assert "ERROR" in study._study_read(ws, "memory/MEMORY.md")

    # 2. _StudySnapshotManager 任务级库数/总字节上限、旧快照即时回收与 EXCLUSIVE 锁超时中断
    pd = tmp_path / "dbs"
    pd.mkdir()
    db_paths: list[Path] = []
    for i in range(4):
        p = pd / f"db_{i}.sqlite3"
        c = sqlite3.connect(str(p))
        c.execute("CREATE TABLE t (k INTEGER, v TEXT)")
        c.execute("INSERT INTO t VALUES (1, ?)", ("x" * 2048,))
        c.commit()
        c.close()
        db_paths.append(p)

    mgr = study._StudySnapshotManager(max_dbs=2, max_total_bytes=128 * 1024)
    try:
        snaps1 = mgr.get_snapshots(db_paths)
        assert len(snaps1) == 2
        # 模拟更新其中一个库，旧快照文件应被即时回收
        first_key = next(iter(snaps1))
        first_snap_path = Path(snaps1[first_key])
        c2 = sqlite3.connect(first_key)
        c2.execute("INSERT INTO t VALUES (2, 'updated')")
        c2.commit()
        c2.close()
        os.utime(first_key, (time.time() + 10, time.time() + 10))
        snaps2 = mgr.get_snapshots([Path(first_key)])
        assert Path(snaps2[first_key]) != first_snap_path
        assert not first_snap_path.exists()

        # 独占锁阻塞测试：挑选尚未缓存的库并加真实 BEGIN EXCLUSIVE 锁，进度回调必须在截止时间内中断 sqlite3.backup()
        uncached_dbs = [p for p in db_paths if str(p) not in snaps1]
        assert uncached_dbs
        locked_db = uncached_dbs[0]
        holder = sqlite3.connect(str(locked_db), isolation_level=None)
        holder.execute("BEGIN EXCLUSIVE")
        try:
            t0 = time.monotonic()
            with pytest.raises(TimeoutError):
                mgr.get_snapshots([locked_db], deadline=t0 + 0.08)
            elapsed = time.monotonic() - t0
            assert elapsed < 0.5
        finally:
            holder.execute("ROLLBACK")
            holder.close()
    finally:
        mgr.close()


def test_hard_wall_clock_deadline_elapsed_and_inner_cancel_no_spin(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from plugins.watch.runtime import _await_uninterruptible

    ws = tmp_path / "ws"
    (ws / "watch").mkdir(parents=True)
    (ws / "watch" / "notes.md").write_text("hello\n", encoding="utf-8")
    now = datetime(2026, 12, 16, 23, 0, tzinfo=CST)

    # 1. 慢沙箱探测（0.5s）在 30ms 墙钟上限下必须快速返回，而非等到 0.5s 后事后判定
    def slow_probe() -> tuple[bool, str]:
        time.sleep(0.5)
        return True, "ok"

    async def _run_probe_timeout() -> tuple[study.StudyResult, float]:
        t0 = time.monotonic()
        res = await study.run_study(
            watch_root=ws / "watch",
            now=now,
            system_prompt="sys",
            user_prompt="user",
            complete=AsyncMock(),
            budget=study.StudyBudget(max_wall_seconds=0.03),
            python_sandbox_probe=slow_probe,
        )
        return res, time.monotonic() - t0

    res_probe, dt_probe = asyncio.run(_run_probe_timeout())
    assert res_probe.status == "timeout" and res_probe.stop_reason == "wall_timeout"
    assert dt_probe < 0.15

    # 2. 慢 study_read 在 40ms 墙钟上限下立即被 asyncio.timeout 截停
    def slow_read(*args: Any, **kwargs: Any) -> str:
        time.sleep(0.5)
        return "late"

    monkeypatch.setattr(study, "_study_read", slow_read)

    async def call_read(_msgs: Any, _tools: Any, _mx: int) -> study.StudyReply:
        return study.StudyReply(
            content="",
            calls=(study.StudyCall("r1", "study_read", {"path": "watch/notes.md"}),),
            usage=ModelUsage(input_tokens=100, output_tokens=20),
        )

    async def _run_read_timeout() -> tuple[study.StudyResult, float]:
        t1 = time.monotonic()
        res = await study.run_study(
            watch_root=ws / "watch",
            now=now,
            system_prompt="sys",
            user_prompt="user",
            complete=call_read,
            budget=study.StudyBudget(max_wall_seconds=0.04),
            python_sandbox_probe=lambda: (False, "off"),
        )
        return res, time.monotonic() - t1

    res_read, dt_read = asyncio.run(_run_read_timeout())
    assert res_read.status == "timeout" and res_read.stop_reason == "wall_timeout"
    assert dt_read < 0.15

    # 3. 模型同步阻塞越过墙钟后返回无工具文本（即使在 finalize_only 步）必须判 wall_timeout，而非 complete/text_only_finalize
    async def sync_blocking_text(_msgs: Any, _tools: Any, _mx: int) -> study.StudyReply:
        time.sleep(0.05)
        return study.StudyReply(content="超时后的口头总结", calls=(), usage=ModelUsage(input_tokens=100, output_tokens=20))

    res_sync = asyncio.run(
        study.run_study(
            watch_root=ws / "watch",
            now=now,
            system_prompt="sys",
            user_prompt="user",
            complete=sync_blocking_text,
            budget=study.StudyBudget(max_model_calls=1, max_wall_seconds=0.02),
            python_sandbox_probe=lambda: (False, "off"),
        )
    )
    assert res_sync.status == "timeout" and res_sync.stop_reason == "wall_timeout"

    # 4. 内部 task 自身被取消时，_await_uninterruptible 必须立即抛出 CancelledError 而绝不死循环
    async def _verify_inner_cancel() -> None:
        inner_ref: list[asyncio.Task[Any]] = []
        orig_create_task = asyncio.create_task

        def capture_task(coro: Any, **kw: Any) -> asyncio.Task[Any]:
            t = orig_create_task(coro, **kw)
            inner_ref.append(t)
            return t

        async def sleeper() -> str:
            await asyncio.sleep(5)
            return "never"

        monkeypatch.setattr(asyncio, "create_task", capture_task)
        try:
            waiter = orig_create_task(_await_uninterruptible(sleeper()))
            await asyncio.sleep(0.01)
            assert len(inner_ref) == 1
            inner_ref[0].cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(waiter, timeout=0.5)
        finally:
            monkeypatch.setattr(asyncio, "create_task", orig_create_task)

    asyncio.run(_verify_inner_cancel())


def test_whitespace_kind_roundtrip_and_unreadable_patterns_dir_fail_closed(tmp_path: Path) -> None:
    watch_root = tmp_path / "watch"
    watch_root.mkdir()
    today = date(2026, 12, 16)

    # 1. kind 为纯空白时先规范化再回退默认值，且生成文档通过严格往返自检，后续正常提交不会冻结
    ok1, _, _, pid1 = study.commit_pattern(watch_root, today, _base_pattern_payload(kind="   ", title="空白类型测试"))
    assert ok1 and pid1 == "P001"
    ok2, _, _, pid2 = study.commit_pattern(watch_root, today, _base_pattern_payload(title="后续正常提交"))
    assert ok2 and pid2 == "P002"

    # 2. patterns 目录不可枚举时（chmod 0o000），_next_pattern_id 必须通过 os.scandir fail-closed 拒写
    if os.geteuid() != 0:
        patterns_dir = watch_root / "patterns"
        patterns_dir.mkdir(exist_ok=True)
        os.chmod(patterns_dir, 0o000)
        try:
            ok3, err3, _, _ = study.commit_pattern(watch_root, today, _base_pattern_payload(title="不可读归档目录"))
            assert not ok3 and ("枚举" in err3 or "检查" in err3 or "读取" in err3)
        finally:
            os.chmod(patterns_dir, 0o755)


def test_post_commit_log_and_cleanup_oserror_preserve_result_and_cancel(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = tmp_path / "ws"
    (ws / "watch" / "loops").mkdir(parents=True)
    (ws / "watch" / "loops" / "study.md").write_text("---\nname: study\nenabled: true\nschedule: manual\n---\n", encoding="utf-8")
    # 把当日日志文件位置做成目录，触发 write_log 真实 OSError
    (ws / "watch" / "log" / "2026-12-16.md").mkdir(parents=True)

    class _FakeCatalog:
        def snapshot(self) -> Any:
            return SimpleNamespace(role_bindings={"default": "m-default"}, models=())

        def validate_chat_selection(self, sel: ChatModelSelection) -> ChatModelSelection:
            return sel

    class _FakeChatModels:
        async def resolve(self, use: Any, choice: Any) -> ChatModelSelection:
            return ChatModelSelection()

        @asynccontextmanager
        async def independent_execution(self, **kwargs: Any) -> AsyncIterator[Any]:
            class _Chat:
                descriptor = SimpleNamespace(model="m-default", reasoning_effort="high")

                async def complete(self, req: Any) -> LLMResponse:
                    return LLMResponse(
                        content="",
                        tool_calls=(
                            ModelToolCall(
                                id="s1",
                                name="submit_pattern",
                                arguments=_base_pattern_payload(title="日志失败仍落账"),
                            ),
                        ),
                        usage=ModelUsage(input_tokens=1000, output_tokens=150),
                    )

            yield SimpleNamespace(chat=lambda: _Chat())

    from plugins.ledger.contract import MESSAGE_CATALOG, MessagePage

    class _FakeCatalogMsg:
        def reader(self, key: str) -> Any:
            empty = MessagePage(messages=(), attachments={}, bindings={}, through_seq=0, has_more=False)
            return SimpleNamespace(page=lambda **kw: empty, read_tail=lambda **kw: empty)

    services: dict[Any, Any] = {
        MODEL_CATALOG: _FakeCatalog(),
        CHAT_MODELS: _FakeChatModels(),
        MESSAGE_CATALOG: _FakeCatalogMsg(),
    }

    class _FakeCtx:
        workspace = ws
        data_root = tmp_path / "data"
        runtime = SimpleNamespace(workspace=ws)

        def workspace_root(self, name: str) -> Path:
            p = ws / name
            p.mkdir(parents=True, exist_ok=True)
            return p

        def require(self, key: Any) -> Any:
            return services[key]

        def report_incident(self, *args: Any, **kwargs: Any) -> None:
            return None

    (tmp_path / "data").mkdir(parents=True)
    rt = Runtime(_FakeCtx(), Config(target="akashic:c1"), watch_enabled=True)  # type: ignore[arg-type]
    now = datetime(2026, 12, 16, 23, 30, tzinfo=CST)

    # 同时模拟 snapshot_mgr.close() 抛 OSError + 提交期间双重外部取消
    orig_close = study._StudySnapshotManager.close

    def failing_close(self: Any) -> None:
        orig_close(self)
        raise OSError("simulated tmpdir cleanup failure")

    monkeypatch.setattr(study._StudySnapshotManager, "close", failing_close)
    entered = threading.Event()
    release = threading.Event()
    orig_commit = study.commit_pattern

    def delayed_commit(root: Path, today: date, payload: Any) -> tuple[bool, str, list[str], str]:
        entered.set()
        release.wait(2.0)
        return orig_commit(root, today, payload)

    monkeypatch.setattr(study, "commit_pattern", delayed_commit)

    async def _run() -> None:
        specs, warnings = loops.load_loops(rt.root, now.date())
        spec = next(s for s in specs if s.name == "study")
        t = asyncio.create_task(rt._execute_loop(now, spec, [], specs, warnings, manual=True, run_id="r-log-err"))
        while not entered.is_set():
            await asyncio.sleep(0.01)
        t.cancel()
        await asyncio.sleep(0.02)
        t.cancel()
        await asyncio.sleep(0.02)
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await t

    asyncio.run(_run())
    run_entry = rt.state.loop_runs["study"][-1]
    assert run_entry["effective"] is True
    assert run_entry["outcome"] == "updated"
    assert run_entry["stop_reason"] == "submitted_on_cancel"
    assert run_entry["pattern_ids"] == ["P001"]
    assert (rt.root / "patterns.md").is_file()


def test_long_watch_md_over_270kb_streaming_contract_and_read_failure_no_rollback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from plugins.watch import questions

    ws = tmp_path / "ws"
    (ws / "watch").mkdir(parents=True)
    # 构造 >270KB 的 WATCH.md，末尾挂有一条合法开口时机规则
    filler = "\n".join(f"- [到 2026-12-30] 超长提醒 {i:04d}：" + ("x" * 240) for i in range(1100))
    tail_rule = "- [长期] 开口时机：超过270KB的末尾规则绝不能被契约误删。"
    huge_watch = f"## 叫醒我\n{filler}\n\n## 留意\n{tail_rule}\n"
    assert len(huge_watch.encode("utf-8")) > 270_000
    watch_md = ws / "watch" / "WATCH.md"
    watch_md.write_text(huge_watch, encoding="utf-8")

    # 1. 流式扫描器完整提取末尾规则，与 questions.timing_rules 完全一致
    files_guard = Files(ws, ("memory", "watch"))
    scanned = files_guard.scan_timing_rules("watch/WATCH.md")
    assert scanned == [tail_rule]
    assert scanned == questions.timing_rules(huge_watch)

    # 2. 基于流式基线执行 contract 不会误删任何规则
    outcome = questions.contract(
        ws / "watch",
        files_guard.read_bounded("watch/WATCH.md") or "",
        "",
        date(2026, 12, 16),
        free=False,
        baseline_timing=scanned,
    )
    assert outcome == ""
    assert tail_rule in watch_md.read_text(encoding="utf-8")

    # 3. 当 scan_timing_rules 返回 None（模拟读取失败）时，_run_agent_detail 跳过破坏性回滚，不清空已有规则
    from plugins.ledger.contract import MESSAGE_CATALOG, MessagePage
    from plugins.programmatic.contract import PROGRAMMATIC

    class _FakeProgrammatic:
        async def call(self, method: str, params: Any) -> dict[str, object]:
            if method == "programmatic/message/result":
                return {"status": "complete"}
            return {}

    class _FakeCatalogMsg:
        def reader(self, key: str) -> Any:
            empty = MessagePage(messages=(), attachments={}, bindings={}, through_seq=0, has_more=False)
            return SimpleNamespace(page=lambda **kw: empty, read_tail=lambda **kw: empty)

    class _FakeChatModels:
        async def resolve(self, use: Any, choice: Any) -> ChatModelSelection:
            return ChatModelSelection()

    services: dict[Any, Any] = {
        PROGRAMMATIC: _FakeProgrammatic(),
        MESSAGE_CATALOG: _FakeCatalogMsg(),
        CHAT_MODELS: _FakeChatModels(),
    }

    class _FakeCtx:
        workspace = ws
        data_root = tmp_path / "data"
        runtime = SimpleNamespace(workspace=ws)

        def workspace_root(self, name: str) -> Path:
            p = ws / name
            p.mkdir(parents=True, exist_ok=True)
            return p

        def require(self, key: Any) -> Any:
            return services[key]

        def report_incident(self, *args: Any, **kwargs: Any) -> None:
            return None

    (tmp_path / "data").mkdir(parents=True)
    rt = Runtime(_FakeCtx(), Config(target="akashic:c1"), watch_enabled=True)  # type: ignore[arg-type]
    now = datetime(2026, 12, 16, 23, 40, tzinfo=CST)
    # 3a. 真实 _run_agent_detail 在 >270KB WATCH.md 且未改动时，流式基线保证不误删尾部规则
    status_ok, _, _ = asyncio.run(
        rt._run_agent_detail(now, "loop-explore", "prompt", "探索", skip_contract=False, free_rules=False)
    )
    assert status_ok == "complete"
    assert tail_rule in watch_md.read_text(encoding="utf-8")

    # 3b. 当 scan_timing_rules 返回 None（模拟读取失败）时，_run_agent_detail 跳过破坏性回滚，不清空已有规则
    monkeypatch.setattr(rt.files, "scan_timing_rules", lambda *a, **kw: None)
    status_none, _, _ = asyncio.run(
        rt._run_agent_detail(now, "loop-explore", "prompt", "探索", skip_contract=False, free_rules=False)
    )
    assert status_none == "complete"
    assert tail_rule in watch_md.read_text(encoding="utf-8")

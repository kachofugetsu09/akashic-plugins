"""Watch 跨源行为研究（study）、OS 隔离沙箱、patterns.md 事务与上下文裁剪回归测试。"""
from __future__ import annotations

import asyncio
import sqlite3
import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from plugins.models.contract import (
    CHAT_MODELS,
    MODEL_CATALOG,
    ChatModelSelection,
    LLMResponse,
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

    # 2. 损坏/非结构化已有文档拒绝覆盖，原文毫发无损
    corrupt_text = "这是用户手写的重要自由笔记，不能被静默清空。\n"
    (watch_root / "patterns.md").write_text(corrupt_text, encoding="utf-8")
    ok_corrupt, err_corrupt, _, _ = study.commit_pattern(watch_root, today, _base_pattern_payload())
    assert not ok_corrupt and "拒绝覆盖" in err_corrupt
    assert (watch_root / "patterns.md").read_text(encoding="utf-8") == corrupt_text
    (watch_root / "patterns.md").unlink()

    # 3. 正常提交 P001 + P002，带统计底表
    ok1, _, ch1, pid1 = study.commit_pattern(
        watch_root, today, _base_pattern_payload(evidence_summary={"n": 34})
    )
    assert ok1 and pid1 == "P001"
    assert "watch/patterns/evidence/P001-20261216.json" in ch1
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
    orig_write = study._atomic_write
    orig_patterns_bytes = (watch_root / "patterns.md").read_bytes()
    orig_arch_bytes = arch_file.read_bytes()

    def failing_write(path: Path, text: str) -> None:
        if path.name == "patterns.md":
            raise OSError("simulated disk full on patterns.md")
        orig_write(path, text)

    monkeypatch.setattr(study, "_atomic_write", failing_write)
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
    monkeypatch.setattr(study, "_atomic_write", orig_write)
    assert not ok_fail and "回滚" in err_fail and ch_fail == []
    assert (watch_root / "patterns.md").read_bytes() == orig_patterns_bytes
    assert arch_file.read_bytes() == orig_arch_bytes
    assert not (watch_root / "patterns" / "evidence" / "P004-20261216.json").exists()

    # 8. 90 天清理保护仍被活跃规律引用的底表，且不误删非系统命名文件
    ev_dir = watch_root / "patterns" / "evidence"
    old_unreferenced = ev_dir / "P999-20260101.json"
    old_unreferenced.write_text("{}", encoding="utf-8")
    custom_note = ev_dir / "manual-20260101.json"
    custom_note.write_text("{}", encoding="utf-8")
    # 把 P001 引用的文件时间模拟成超期，传入 protected_refs 应被保护
    removed = study.prune_old_evidence(
        watch_root,
        date(2027, 6, 1),
        protected_refs=["patterns/evidence/P001-20261216.json"],
    )
    assert removed == 1
    assert not old_unreferenced.exists()
    assert (ev_dir / "P001-20261216.json").exists()
    assert custom_note.exists()


def test_study_python_real_os_sandbox_and_fail_closed(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    (ws / "watch" / "timeline").mkdir(parents=True)
    (ws / "memory" / "topics").mkdir(parents=True)
    (ws / "plugin-data" / "sample").mkdir(parents=True)
    (ws / "watch" / "timeline" / "2026-12.md").write_text("- 12-16 09:00 起床\n", encoding="utf-8")
    (ws / "memory" / "VEDA.md").write_text("SECRET_PERSONA\n", encoding="utf-8")
    (ws / "sessions.db").write_bytes(b"PRIVATE_SESSIONS_DATA")
    (ws / ".plugin-credentials").write_text("TOP_SECRET_TOKEN\n", encoding="utf-8")

    db_path = ws / "plugin-data" / "sample" / "events.sqlite3"
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE t (k TEXT, v INT)")
    conn.executemany("INSERT INTO t VALUES (?, ?)", [("a", 10), ("b", 20)])
    conn.commit()
    conn.close()

    ok_sandbox, reason = study.probe_python_sandbox()
    if ok_sandbox:
        # 1. 白名单读取 + 普通 str.replace / datetime.replace 不误伤
        out = study._study_python(
            ws,
            "import datetime, pathlib, sqlite3\n"
            "c = sqlite3.connect(pathlib.Path(WORKSPACE) / 'plugin-data/sample/events.sqlite3')\n"
            "s = c.execute('SELECT SUM(v) FROM t').fetchone()[0]\n"
            "dt = datetime.datetime(2026, 12, 16, 9, 0).replace(minute=30)\n"
            "txt = 'a_b'.replace('_', '-')\n"
            "print(f'sum={s} dt={dt.strftime(\"%H:%M\")} txt={txt}')\n",
        )
        assert "sum=30 dt=09:30 txt=a-b" in out

        # 2. 内核阻断 sessions.db / VEDA.md / .plugin-credentials / 写文件 / 联网 / 执行外部命令
        for label, snippet in [
            ("sessions.db", "open(WORKSPACE + '/sessions.db', 'rb').read(4)"),
            ("VEDA.md", "open(WORKSPACE + '/memory/VEDA.md').read(4)"),
            ("creds", "open(WORKSPACE + '/.plugin-credentials').read(4)"),
            ("write", "open(WORKSPACE + '/watch/timeline/pwn.txt', 'w').write('x')"),
            ("os_open_write", "import os; os.open('/tmp/pwn_study.txt', os.O_CREAT | os.O_WRONLY)"),
            ("sql_write", "import sqlite3; c=sqlite3.connect(WORKSPACE+'/plugin-data/sample/events.sqlite3'); c.execute('DELETE FROM t')"),
            ("net", "import socket; s=socket.socket(); s.settimeout(0.5); s.connect(('1.1.1.1', 80))"),
            ("exec", "import subprocess; subprocess.run(['/bin/sh', '-c', 'echo hi'])"),
        ]:
            res = study._study_python(ws, snippet)
            assert res.startswith("ERROR"), f"{label} should be blocked by kernel sandbox, got: {res}"

        # 3. 狂印海量输出时有界捕获并中止，长度严格 <= max_chars
        flood = study._study_python(ws, "for _ in range(50000): print('X' * 100)", max_chars=400)
        assert len(flood) <= 400
        assert "truncated" in flood
    else:
        # 隔离不可用环境下直接 fail-closed
        res = study._study_python(ws, "print(1)")
        assert res.startswith("ERROR") and "OS 级隔离" in res, reason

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


def test_run_study_hard_token_budget_missing_usage_and_multi_tool_char_cap(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    watch_root = ws / "watch"
    (watch_root / "journal").mkdir(parents=True)
    (watch_root / "journal" / "2026-12-16.md").write_text("\n".join(f"- 09:{i:02d} " + ("内容" * 60) for i in range(60)), encoding="utf-8")
    now = datetime(2026, 12, 16, 23, 0, tzinfo=CST)

    # 1. 输入 token 硬预算（1000）必须在超限前硬停，绝不跑满 14 步
    calls_1 = 0

    async def loop_invalid(messages: Any, tools: Any, max_out: int) -> study.StudyReply:
        nonlocal calls_1
        calls_1 += 1
        return study.StudyReply(
            "",
            (study.StudyCall(f"s{calls_1}", "submit_pattern", {"title": "缺字段"}),),
            usage=ModelUsage(input_tokens=600, output_tokens=50),
        )

    res1 = asyncio.run(
        study.run_study(
            watch_root=watch_root,
            now=now,
            system_prompt="sys",
            user_prompt="usr",
            complete=loop_invalid,
            budget=study.StudyBudget(max_model_calls=14, max_input_tokens=1000),
            python_sandbox_probe=lambda: (False, "off"),
        )
    )
    assert res1.status == "budget_exhausted"
    assert res1.stop_reason == "input_token_budget"
    assert res1.model_calls <= 2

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

    # 3. 单轮 8 个并发 study_read 不突破 max_total_tool_chars=1200，且单次 <= max_tool_output_chars=500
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
    # 最多只真正执行了 3 次（500 + 500 + 200 = 1200），剩余被拒
    assert res3.query_calls <= 3
    actual_reads = [m for m in captured_tool_msgs if not m.startswith("ERROR:")]
    assert all(len(m) <= 500 for m in actual_reads)
    assert sum(len(m) for m in actual_reads) <= 1200


def test_run_study_commit_critical_section_and_model_timeout_distinction(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    watch_root = tmp_path / "ws" / "watch"
    watch_root.mkdir(parents=True)
    now = datetime(2026, 12, 16, 23, 0, tzinfo=CST)

    # 1. 提交临界区跨越 max_wall_seconds：必须等待提交完成并如实回报 updated 与 changed_files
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

    # 2. 单次模型请求超时与整轮 300s 墙钟超时严格区分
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


def test_runtime_execute_study_manual_full_chain_exclusion_and_model_fallback(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    (ws / "watch" / "loops").mkdir(parents=True)
    (ws / "memory" / "topics").mkdir(parents=True)
    (ws / "memory" / "topics" / "user.md").write_text("## 长期的\n- 测试画像\n", encoding="utf-8")
    (ws / "watch" / "WATCH.md").write_text("## 叫醒我\n\n## 留意\n", encoding="utf-8")
    (ws / "watch" / "loops" / "study.md").write_text("---\nname: study\nenabled: true\nschedule: every 72h\n---\n", encoding="utf-8")
    # 停用其余四环，验证即使 study 启用了 every 72h，validate_run_target("loops") 与 _kick("loops") 都不执行 study
    for other in ("curate", "explore", "memory", "meta"):
        (ws / "watch" / "loops" / f"{other}.md").write_text(f"---\nname: {other}\nenabled: false\n---\n", encoding="utf-8")

    class _FakeCatalog:
        def __init__(self, allow_high: bool, empty_caps: bool = False) -> None:
            self.allow_high = allow_high
            self.empty_caps = empty_caps

        def snapshot(self) -> Any:
            models = (SimpleNamespace(id="m-default", supported_reasoning_efforts=()),) if self.empty_caps else ()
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

    # 2. 显式 _kick("study") 正常执行并写账本、面板可读
    asyncio.run(rt._kick("study"))
    assert captured_effort == ["high"]
    assert (rt.root / "patterns.md").is_file()
    run_entry = rt.state.loop_runs["study"][-1]
    assert run_entry["effective"] is True
    assert run_entry["outcome"] == "updated"
    assert run_entry["input_tokens"] == 1500
    assert run_entry["reasoning_effort"] == "high"
    assert run_entry["pattern_ids"] == ["P001"]

    ledger = panel.read_ledger(rt.root, now.date())
    p_data = ledger["patterns"]
    assert isinstance(p_data, dict)
    assert p_data["total"] == 1
    assert p_data["items"][0]["id"] == "P001"

    # 3. 不支持 high 或能力列表为空时均安全回退基础配置
    specs, _ = loops.load_loops(rt.root, now.date())
    study_spec = next(s for s in specs if s.name == "study")
    services[MODEL_CATALOG] = _FakeCatalog(allow_high=False)
    sel_fb, eff_fb = asyncio.run(rt._resolve_loop_model(study_spec))
    assert sel_fb.reasoning_effort is None and eff_fb is None

    services[MODEL_CATALOG] = _FakeCatalog(allow_high=True, empty_caps=True)
    sel_empty, eff_empty = asyncio.run(rt._resolve_loop_model(study_spec))
    assert sel_empty.reasoning_effort is None and eff_empty is None

"""Watch 跨源行为研究（study）、patterns.md 与上下文裁剪回归测试。"""
from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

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
    _fit_loop_context,
)
from plugins.watch.settings import Config

CST = timezone(timedelta(hours=8))


def test_study_override_shorthand_reasoning_effort_and_review_off_guard(tmp_path: Path) -> None:
    loops_dir = tmp_path / "loops"
    loops_dir.mkdir(parents=True)

    # 1. 工作区简写启用 study（省略正文）：应继承内置正文与 high 推理档
    (loops_dir / "study.md").write_text("---\nname: study\nenabled: true\nschedule: every 72h\n---\n", encoding="utf-8")
    specs, warnings = loops.load_loops(tmp_path, date(2026, 12, 16))
    assert not warnings
    by_name = {s.name: s for s in specs}
    assert by_name["study"].enabled is True
    assert by_name["study"].source == "override"
    assert by_name["study"].reasoning_effort == "high"
    assert "实证方法" in by_name["study"].body

    # 2. review_at=off 时，study 的 every 调度不自动触发
    now = datetime(2026, 12, 16, 10, 0, tzinfo=CST)
    due_off = loops.due_loops(specs, loop_days={}, loop_last={}, now=now, review_at="off")
    assert all(s.name != "study" for s in due_off)
    due_on = loops.due_loops(specs, loop_days={}, loop_last={}, now=now, review_at="05:00")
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


def test_clip_orders_preserves_timing_and_calibration_rules_on_large_watch_md() -> None:
    wake_lines = [f"- [到 2026-12-30] 叫醒条目 {i}：{'很长的待办内容说明' * 12}" for i in range(75)]
    timing_rule = "- [到 2027-01-15] 开口时机：非紧急内容待递时优先在退游或醒后准备窗核对状态，乘车时不发长文。"
    calib_rule = "- [长期] 测量采信：判断是否清醒优先核对主动手机交互，Fitbit 实时流可能滞后。"
    note_lines = [f"- [到 2027-01-10] 常规留意 {i}：{'一些普通降噪规则描述' * 6}" for i in range(15)]
    note_lines.append(timing_rule)
    note_lines.append(calib_rule)
    raw = "# 值班嘱托\n\n## 叫醒我\n" + "\n".join(wake_lines) + "\n\n## 留意\n" + "\n".join(note_lines)
    assert len(raw) > 10_000

    clipped = _clip_orders(raw, 4500)
    assert len(clipped) <= 4500
    assert "## 叫醒我" in clipped
    assert "## 留意" in clipped
    assert timing_rule in clipped
    assert calib_rule in clipped
    assert "已按优先级截断" in clipped

    fitted = _fit_loop_context(orders=raw, patterns="## P001 规律\n状态：初步支持", budget=12000)
    assert timing_rule in fitted["orders"]
    assert calib_rule in fitted["orders"]
    assert "P001" in fitted["patterns"]


def test_clip_profile_preserves_recent_section() -> None:
    long_items = "\n".join(f"- **长期条 {i}**：{'非常详细的个人长期背景与设备清单' * 12}" for i in range(45))
    recent_block = "## 这阵子的\n\n- **关键近况**：12-30 有期末闭卷考，正在推进 Akashic 语音与 Live2D。"
    raw = f"---\ndescription: profile\n---\n\n## 长期的\n\n{long_items}\n\n{recent_block}\n"
    assert len(raw) > 8000

    clipped = _clip_profile(raw, 8000)
    assert len(clipped) <= 8000
    assert "## 这阵子的" in clipped
    assert "12-30 有期末闭卷考" in clipped
    assert "长期段已按容量裁剪" in clipped


def test_extract_guidance_and_scene_prompt_injection() -> None:
    watch_md = (
        "## 叫醒我\n"
        "- [到 2026-12-30] 叫醒条目\n\n"
        "## 留意\n"
        "- [到 2027-01-10] 常规降噪：忽略水帖\n"
        "- [到 2027-01-15] 开口时机：游戏进行中不发非紧急长文。\n"
        "- [长期] 测量采信：起床优先核对手机主动交互与 Solitude。\n"
    )
    guidance = _extract_guidance(watch_md)
    assert "开口时机：游戏进行中不发非紧急长文。" in guidance
    assert "测量采信：起床优先核对手机主动交互与 Solitude。" in guidance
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
    assert "开口时机：游戏进行中不发非紧急长文。" in prompt


def test_commit_pattern_validation_capacity_archive_and_evidence(tmp_path: Path) -> None:
    watch_root = tmp_path / "watch"
    watch_root.mkdir()
    today = date(2026, 12, 16)

    base_payload: dict[str, Any] = {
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
        "evidence_summary": {"n": 34, "early_median": "02:54", "free_median": "04:24"},
    }

    ok, msg, changed, pid = study.commit_pattern(watch_root, today, base_payload)
    assert ok, msg
    assert pid == "P001"
    assert "watch/patterns.md" in changed
    assert "watch/patterns/evidence/P001-20261216.json" in changed

    # 非法 status 不改动已有文件
    before = (watch_root / "patterns.md").read_text(encoding="utf-8")
    ok_bad, _, _, _ = study.commit_pattern(watch_root, today, {**base_payload, "status": "铁律"})
    assert not ok_bad
    assert (watch_root / "patterns.md").read_text(encoding="utf-8") == before

    # 超大 evidence_summary（>32KB）被拒绝
    ok_big, _, _, _ = study.commit_pattern(
        watch_root, today, {**base_payload, "evidence_summary": {"blob": "x" * 40_000}}
    )
    assert not ok_big

    # 幂等修订 P001 保留证据索引且不重复生成 P002
    ok_upd, _, _, pid_upd = study.commit_pattern(
        watch_root, today, {**{k: v for k, v in base_payload.items() if k != "evidence_summary"}, "pattern_id": "P001", "status": "多次复现"}
    )
    assert ok_upd and pid_upd == "P001"
    entries = study.parse_patterns((watch_root / "patterns.md").read_text(encoding="utf-8"))
    assert len(entries) == 1
    assert entries[0].status == "多次复现"
    assert entries[0].evidence_ref == "patterns/evidence/P001-20261216.json"

    # 填满 12 条后，第 13 条无过期候选且未指定 retire_id 应被拒绝
    for i in range(2, 13):
        ok_i, _, _, _ = study.commit_pattern(
            watch_root, today, {**{k: v for k, v in base_payload.items() if k != "evidence_summary"}, "title": f"规律 {i}"}
        )
        assert ok_i
    ok_13, err_13, _, _ = study.commit_pattern(
        watch_root, today, {**{k: v for k, v in base_payload.items() if k != "evidence_summary"}, "title": "规律 13"}
    )
    assert not ok_13 and "上限" in err_13

    # 指定 retire_id 归档 P002 后允许新增 P013
    ok_ret, _, ch_ret, pid_13 = study.commit_pattern(
        watch_root,
        today,
        {**{k: v for k, v in base_payload.items() if k != "evidence_summary"}, "title": "规律 13", "retire_id": "P002", "retire_reason": "superseded"},
    )
    assert ok_ret and pid_13 == "P013"
    assert "watch/patterns/archive-2026-12.md" in ch_ret
    assert "P002" in (watch_root / "patterns" / "archive-2026-12.md").read_text(encoding="utf-8")

    # 清理 >90 天旧底表
    old_ev = watch_root / "patterns" / "evidence" / "P001-20260101.json"
    old_ev.write_text("{}", encoding="utf-8")
    assert study.prune_old_evidence(watch_root, today) == 1
    assert not old_ev.exists()


def test_study_python_readonly_and_sandbox_guards(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    (ws / "watch").mkdir(parents=True)
    db_path = ws / "watch" / "sample.sqlite3"
    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE t (k TEXT, v INT)")
    conn.executemany("INSERT INTO t VALUES (?, ?)", [("a", 10), ("b", 20)])
    conn.commit()
    conn.close()

    # 1. 合法只读统计
    ok_out = study._study_python(
        ws,
        "import sqlite3, pathlib\n"
        "c = sqlite3.connect(str(pathlib.Path(WORKSPACE) / 'watch/sample.sqlite3'))\n"
        "print('sum=', c.execute('SELECT SUM(v) FROM t').fetchone()[0])\n",
    )
    assert "sum= 30" in ok_out

    # 2. 拦截写文件（静态与运行时双层）
    bad_write = study._study_python(ws, "open(WORKSPACE + '/watch/pwn.txt', 'w').write('x')")
    assert bad_write.startswith("ERROR")
    assert not (ws / "watch" / "pwn.txt").exists()

    # 3. 拦截绕过静态正则的动态写文件（由运行时 _SANDBOX_BOOTSTRAP 捕获）
    bad_dyn = study._study_python(ws, "m = 'w'\nopen(WORKSPACE + '/watch/pwn2.txt', m).write('x')")
    assert bad_dyn.startswith("ERROR")
    assert not (ws / "watch" / "pwn2.txt").exists()

    # 4. 拦截网络、敏感路径与 SQL 写
    assert study._study_python(ws, "import socket\nsocket.create_connection(('1.1.1.1', 80))").startswith("ERROR")
    assert study._study_python(ws, "print('feishu')").startswith("ERROR")
    assert study._study_python(ws, "import sqlite3; c=sqlite3.connect(WORKSPACE+'/watch/sample.sqlite3'); c.execute('DELETE FROM t')").startswith("ERROR")


def test_run_study_budget_finalize_and_unauthorized_tool(tmp_path: Path) -> None:
    watch_root = tmp_path / "ws" / "watch"
    watch_root.mkdir(parents=True)
    (watch_root / "journal").mkdir()
    (watch_root / "journal" / "2026-12-16.md").write_text("- 09:00 正常起床\n", encoding="utf-8")
    now = datetime(2026, 12, 16, 23, 0, tzinfo=CST)

    # Case 1: 尝试越权工具 + 超步数预算前强制收口提交
    seen_tool_names: list[list[str]] = []

    async def fake_complete(messages: Any, tools: Any, max_out: int) -> study.StudyReply:
        names = [t["function"]["name"] for t in tools]
        seen_tool_names.append(names)
        step = len(seen_tool_names)
        if step == 1:
            return study.StudyReply(
                "",
                (study.StudyCall("c1", "message_push", {"message": "hi"}),),
                model="test-model",
                usage=ModelUsage(input_tokens=1000, output_tokens=100),
            )
        if step == 2:
            # 第 2 步（max_model_calls=3 的倒数第 2 步）应已收窄为 FINALIZE_TOOLS
            assert set(names) == {"submit_pattern", "finish_study"}
            return study.StudyReply(
                "",
                (study.StudyCall("c2", "finish_study", {"outcome": "no_change", "summary": "样本不足，维持原判"}),),
                model="test-model",
                usage=ModelUsage(input_tokens=1200, output_tokens=80),
            )
        raise AssertionError("should have finished on step 2")

    res = asyncio.run(
        study.run_study(
            watch_root=watch_root,
            now=now,
            system_prompt="sys",
            user_prompt="usr",
            complete=fake_complete,
            budget=study.StudyBudget(max_model_calls=3, max_query_calls=2),
            requested_reasoning_effort="high",
            effective_reasoning_effort="high",
        )
    )
    assert res.status == "complete"
    assert res.outcome == "no_change"
    assert res.changed_files == []
    assert res.input_tokens == 2200
    assert res.model_calls == 2


def test_runtime_execute_study_and_model_fallback_and_panel(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    (ws / "watch" / "loops").mkdir(parents=True)
    (ws / "memory" / "topics").mkdir(parents=True)
    (ws / "memory" / "topics" / "user.md").write_text("## 长期的\n- 测试画像\n", encoding="utf-8")
    (ws / "watch" / "WATCH.md").write_text("## 叫醒我\n\n## 留意\n", encoding="utf-8")
    (ws / "watch" / "loops" / "study.md").write_text("---\nname: study\nenabled: true\n---\n", encoding="utf-8")

    # 模拟空默认选择 + validate_chat_selection 成功与失败两种场景
    class _FakeCatalog:
        def __init__(self, allow_high: bool) -> None:
            self.allow_high = allow_high

        def snapshot(self) -> Any:
            return SimpleNamespace(role_bindings={"default": "m-default"}, models=())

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
                descriptor = SimpleNamespace(model=model_id or "default")

                async def complete(self, req: Any) -> LLMResponse:
                    return LLMResponse(
                        content="",
                        tool_calls=(
                            ModelToolCall(
                                id="s1",
                                name="submit_pattern",
                                arguments={
                                    "title": "工作日准备压缩",
                                    "status": "初步支持",
                                    "kind": "时间分布",
                                    "recheck": "2027-01-10",
                                    "scope": "工作日通勤",
                                    "evidence": "16 次通勤 P50 50.5m，准备 P50 7m。",
                                    "limits": "早醒样本较少。",
                                    "counterexample": "12-16 早醒准备膨胀至 60m。",
                                    "alternatives": "帕金森膨胀 vs 弹性打卡锚点。",
                                    "impact": "早醒日不催出门。",
                                    "next_check": "追踪下 10 个工作日首次交互与离家差。",
                                },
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

    # 手动全链不包含 study（即使启用了）
    specs, warnings = loops.load_loops(rt.root, now.date())
    study_spec = next(s for s in specs if s.name == "study")
    status = asyncio.run(rt._execute_loop(now, study_spec, [], specs, warnings, manual=True, run_id="r1"))
    assert status == "complete"
    assert captured_effort == ["high"]
    assert (rt.root / "patterns.md").is_file()
    run_entry = rt.state.loop_runs["study"][-1]
    assert run_entry["effective"] is True
    assert run_entry["outcome"] == "updated"
    assert run_entry["input_tokens"] == 1500
    assert run_entry["pattern_ids"] == ["P001"]

    # 面板读取 patterns
    ledger = panel.read_ledger(rt.root, now.date())
    p_data = ledger["patterns"]
    assert isinstance(p_data, dict)
    assert p_data["total"] == 1
    assert p_data["items"][0]["id"] == "P001"

    # 不支持 high 推理档时自动安全回退
    services[MODEL_CATALOG] = _FakeCatalog(allow_high=False)
    sel_fb, eff_fb = asyncio.run(rt._resolve_loop_model(study_spec))
    assert sel_fb.reasoning_effort is None
    assert eff_fb is None

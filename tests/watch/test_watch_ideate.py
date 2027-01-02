from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from plugins.watch import loops, wake
from plugins.watch.runtime import Runtime, _fit_loop_context
from plugins.watch.settings import Config

CST = timezone(timedelta(hours=8))


def _make_scene(now: datetime, root: str) -> wake.Scene:
    return wake.Scene(
        now=now,
        root=root,
        talk="",
        state="在线",
        trail="",
        stats="",
        inbox=0,
        notes=0,
        questions=0,
        channel="akashic",
        chat_id="main",
    )


def test_builtin_ideate_spec_schedule_and_review_off(tmp_path: Path) -> None:
    watch_dir = tmp_path / "watch"
    specs, warnings = loops.load_loops(watch_dir, date(2027, 1, 2))
    assert not warnings
    assert "ideate" in loops.BUILTIN_ORDER
    by_name = {s.name: s for s in specs}
    ideate = by_name["ideate"]
    assert ideate.source == "builtin"
    assert ideate.enabled is True
    assert ideate.schedule == "every 72h"
    assert ideate.reasoning_effort == "high"
    assert ideate.context == ("state", "sparks")

    t0 = datetime(2027, 1, 2, 10, 0, tzinfo=CST)
    all_daily_done = {"curate": "2027-01-02", "explore": "2027-01-02", "study": "2027-01-02", "memory": "2027-01-02", "meta": "2027-01-02"}

    # 首次运行到期
    due0 = loops.due_loops(specs, loop_days=all_daily_done, loop_last={}, now=t0, review_at="05:00")
    assert [s.name for s in due0] == ["ideate"]

    t_mid = t0 + timedelta(hours=71, minutes=59)
    mid_day = f"{t_mid:%Y-%m-%d}"
    mid_daily_done = {k: mid_day for k in ("curate", "explore", "study", "memory", "meta")}

    # 72h 内不再重复触发
    due_mid = loops.due_loops(
        specs,
        loop_days=mid_daily_done,
        loop_last={"ideate": t0.isoformat()},
        now=t_mid,
        review_at="05:00",
    )
    assert due_mid == []

    t_next = t0 + timedelta(hours=72)
    next_day = f"{t_next:%Y-%m-%d}"
    next_daily_done = {k: next_day for k in ("curate", "explore", "study", "memory", "meta")}

    # 满 72h 再次到期
    due_next = loops.due_loops(
        specs,
        loop_days=next_daily_done,
        loop_last={"ideate": t0.isoformat()},
        now=t_next,
        review_at="05:00",
    )
    assert [s.name for s in due_next] == ["ideate"]

    # review_at=off 时内置 ideate 停用，但用户自建 every Loop 照常运行
    (watch_dir / "loops").mkdir(parents=True)
    (watch_dir / "loops" / "custom_ping.md").write_text(
        "---\nname: custom_ping\nlabel: 自定义巡检\nschedule: every 6h\nenabled: true\n---\n检查状态\n",
        encoding="utf-8",
    )
    specs_with_custom, _ = loops.load_loops(watch_dir, date(2027, 1, 2))
    due_off = loops.due_loops(specs_with_custom, loop_days={}, loop_last={}, now=t0, review_at="off")
    assert [s.name for s in due_off] == ["custom_ping"]
    next_off = loops.next_due_at(specs_with_custom, loop_days={}, loop_last={"custom_ping": t0.isoformat()}, now=t0, review_at="off")
    assert next_off == t0 + timedelta(hours=6)


def test_sparks_context_prompt_and_budget_clipping(tmp_path: Path) -> None:
    specs, _ = loops.load_loops(tmp_path / "watch", date(2027, 1, 2))
    ideate = next(s for s in specs if s.name == "ideate")
    now = datetime(2027, 1, 2, 16, 0, tzinfo=CST)
    scene = _make_scene(now, str(tmp_path))

    # 冷启动未创建 sparks.md 时的引导
    prompt_empty = wake.loop_prompt(scene, ideate, sparks_text="")
    assert "watch/sparks.md" in prompt_empty
    assert "尚未创建" in prompt_empty

    # 已有薄索引时注入索引并提示按需 read_file
    sparks_index = "# 共创念头索引\n- `alpha-idea` — 轻量测试方向 → `watch/sparks/alpha-idea.md`"
    prompt_filled = wake.loop_prompt(scene, ideate, sparks_text=sparks_index)
    assert "alpha-idea" in prompt_filled
    assert "read_file" in prompt_filled

    # 预算裁剪能保留头部核心索引并遵守上限
    huge_sparks = "\n".join(f"- `idea-{i}` — 方向描述 {i} → `watch/sparks/idea-{i}.md`" for i in range(400))
    fitted = _fit_loop_context(sparks=huge_sparks, budget=4000)
    assert fitted["sparks"].startswith("- `idea-0`")
    assert len(fitted["sparks"]) <= 4000


def test_watched_fingerprints_tracks_sparks_index_and_detail_files(tmp_path: Path) -> None:
    ws = tmp_path / "workspace"
    (ws / "watch" / "sparks").mkdir(parents=True)
    rt = Runtime.__new__(Runtime)
    rt.root = ws / "watch"
    rt.config = Config(target="akashic:test")
    now = datetime(2027, 1, 2, 16, 0, tzinfo=CST)

    before = rt._watched_fingerprints(now)
    assert "watch/sparks.md" not in before

    (ws / "watch" / "sparks.md").write_text("# index\n- `demo`\n", encoding="utf-8")
    (ws / "watch" / "sparks" / "demo.md").write_text("# demo detail\n", encoding="utf-8")
    (ws / "watch" / "sparks" / ".hidden.md").write_text("ignored", encoding="utf-8")

    after = rt._watched_fingerprints(now)
    changed = sorted(k for k in set(before) | set(after) if before.get(k) != after.get(k))
    assert changed == ["watch/sparks.md", "watch/sparks/demo.md"]

    runs: dict[str, list[dict[str, object]]] = {}
    loops.record_loop_run(
        runs,
        "ideate",
        now=now,
        status="complete",
        duration_s=12.5,
        changed_files=changed,
        pushed=False,
        session_id="programmatic:watch-ideate-test",
    )
    assert runs["ideate"][-1]["effective"] is True
    assert runs["ideate"][-1]["changed"] == ["watch/sparks.md", "watch/sparks/demo.md"]


def test_ideate_and_meta_prompts_have_guardrails_and_no_personal_hardcoding(tmp_path: Path) -> None:
    specs, _ = loops.load_loops(tmp_path / "watch", date(2027, 1, 2))
    by_name = {s.name: s for s in specs}
    ideate_body = by_name["ideate"].body
    meta_body = by_name["meta"].body

    # 关键机制约束存在
    assert "read_file" in ideate_body
    assert "watch/sparks/<slug>.md" in ideate_body
    assert "零新增" in ideate_body
    assert "7 天" in ideate_body
    assert "ideate" in meta_body and "豁免" in meta_body

    # 内置开源插件正文不得包含特定个人隐私硬编码
    for forbidden in ("花月", "c2562f95", "kachofugetsu09", "飞书", "5900XT"):
        assert forbidden not in ideate_body
        assert forbidden not in meta_body

    curate_body = by_name["curate"].body
    explore_body = by_name["explore"].body
    assert "显式兴趣" in curate_body
    assert "显式兴趣" in explore_body
    assert "curated_events" in curate_body
    assert "curated_events" in explore_body
    assert "不要用实验代码巡视无关文件系统" not in curate_body
    skill_text = (Path(loops.__file__).resolve().parent / "skills" / "watch" / "SKILL.md").read_text(encoding="utf-8")
    assert "只用来看这台机器自己的状态" not in skill_text
    assert "curated_events" in skill_text
    for forbidden in ("花月", "c2562f95", "kachofugetsu09", "飞书", "5900XT"):
        assert forbidden not in curate_body
        assert forbidden not in explore_body
        assert forbidden not in skill_text

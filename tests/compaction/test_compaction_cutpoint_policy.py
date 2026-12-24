"""测试切点规划预算（摘要占用、滞回净空、中小窗口自适应保留）与软水位最小净节省防抖。"""
from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from agent.plugin_composition.config_input import save_config
from plugins.channels.contract import CHANNEL_INPUT_V2, ChannelInboundMessage
from plugins.compaction.plugin import (
    Config,
    _plan_cutpoint_budget,
    _soft_saving_sufficient,
)
from tests.test_background_jobs import _finished, _rows_until
from tests.test_default_reply import application, live_root


def test_cutpoint_budget_accounts_for_parent_summary_and_hysteresis_on_small_window() -> None:
    expected, soft_limit, soft_target, keep_recent = _plan_cutpoint_budget(
        window=64_000,
        max_summary_tokens=8192,
        keep_recent_tokens=20_000,
        parent_summary_tokens=6500,
    )
    assert expected == 6500
    assert soft_limit == int(64_000 * 0.74)
    assert soft_target == soft_limit - 6400
    assert keep_recent == 16_000


def test_cutpoint_budget_preserves_user_keep_recent_on_large_window() -> None:
    expected, soft_limit, soft_target, keep_recent = _plan_cutpoint_budget(
        window=200_000,
        max_summary_tokens=8192,
        keep_recent_tokens=20_000,
        parent_summary_tokens=0,
    )
    assert expected == 4096
    assert soft_limit == int(200_000 * 0.74)
    assert soft_target == soft_limit - 20_000
    assert keep_recent == 20_000


def test_cutpoint_budget_caps_expected_summary_at_max_summary_tokens() -> None:
    expected, _, _, _ = _plan_cutpoint_budget(
        window=64_000,
        max_summary_tokens=8192,
        keep_recent_tokens=20_000,
        parent_summary_tokens=12_000,
    )
    assert expected == 8192


def test_soft_saving_skips_micro_compaction_when_unsettled_tail_dominates() -> None:
    ok, saving, minimum = _soft_saving_sufficient(
        before=39_000,
        planned_without_summary=30_000,
        expected_summary_tokens=7_000,
    )
    assert ok is False
    assert saving == 2_000
    assert minimum == 3_900


def test_soft_saving_allows_compaction_when_net_saving_meets_threshold() -> None:
    ok, saving, minimum = _soft_saving_sufficient(
        before=39_000,
        planned_without_summary=24_000,
        expected_summary_tokens=7_000,
    )
    assert ok is True
    assert saving == 8_000
    assert minimum == 3_900


def test_soft_limit_cap_only_lowers_large_window_and_keeps_hysteresis() -> None:
    config = Config(soft_limit_tokens=400_000)
    for window, limit, target in ((1_000_000, 400_000, 300_000), (64_000, 47_360, 40_960)):
        _, actual, after, _ = _plan_cutpoint_budget(
            window=window, max_summary_tokens=config.max_summary_tokens,
            keep_recent_tokens=config.keep_recent_tokens, parent_summary_tokens=0,
            soft_limit_cap=config.soft_limit_tokens,
        )
        assert (actual, after) == (limit, target)


@pytest.mark.asyncio
@pytest.mark.parametrize("cap", [None, 4000])
async def test_optional_cap_triggers_before_default_watermark(tmp_path: Path, cap: int | None) -> None:
    """同一段约 4700 tokens 的历史在 10k 窗口下只应触发主动调低的水位。"""
    def configure(_root: Path) -> None:
        settings = {"max_summary_tokens": 1024}
        if cap is not None:
            settings["soft_limit_tokens"] = cap
        save_config(tmp_path / "workspace/plugin-data/compaction-builtin", settings)

    async with application(tmp_path, replying=True, compaction=True, extra_sources=configure) as (log, host):
        for i, text in enumerate(("word " * 3600, "next"), 1):
            async with live_root(host) as root:
                await root.context.require(CHANNEL_INPUT_V2)("test:room", f"u{i}", ChannelInboundMessage(
                    "test", "user", "room", text, datetime(2026, 10, 11, tzinfo=UTC), {},
                ))
            rows = await _rows_until(log, lambda rows: _finished(rows, i))
            if i == 1:
                before = tuple(rows)
        assert tuple(rows)[:len(before)] == before
        assert any(p.kind == "context.summary" for p in rows[-1].body.parts) == (cap is not None)

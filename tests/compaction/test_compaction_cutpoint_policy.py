"""测试切点规划预算（摘要占用、滞回净空、中小窗口自适应保留）与软水位最小净节省防抖。"""
from __future__ import annotations

from plugins.compaction.plugin import (
    _plan_cutpoint_budget,
    _soft_saving_sufficient,
)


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

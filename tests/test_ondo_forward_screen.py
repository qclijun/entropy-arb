"""Public-seam checks for the Ondo multi-day forward screen (ticket 18)."""
import datetime as dt
import importlib.util
import json
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

ROOT = Path(__file__).resolve().parents[1]
PATH = ROOT / ".scratch/ondo-lp-maker-build/assets/forward-2026-12-08/forward.py"
SPEC = importlib.util.spec_from_file_location("ondo_forward_screen", PATH)
assert SPEC and SPEC.loader
forward = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(forward)
ET = ZoneInfo("America/New_York")


def ts(text):
    return dt.datetime.fromisoformat(text).replace(tzinfo=ET).timestamp()


def test_sessions_cover_four_et_workdays_with_explicit_overnight_boundaries():
    # One whole-object assertion: a mutation cannot mask a later field assertion.
    assert forward.build_sessions("2026-12-07", "2026-12-10") == {
        "2026-12-07": {
            "night": (ts("2026-12-06T20:00"), ts("2026-12-07T04:00")),
            "pre": (ts("2026-12-07T04:00"), ts("2026-12-07T09:30")),
            "rth": (ts("2026-12-07T09:30"), ts("2026-12-07T16:00")),
            "after": (ts("2026-12-07T16:00"), ts("2026-12-07T20:00")),
        },
        "2026-12-08": {
            "night": (ts("2026-12-07T20:00"), ts("2026-12-08T04:00")),
            "pre": (ts("2026-12-08T04:00"), ts("2026-12-08T09:30")),
            "rth": (ts("2026-12-08T09:30"), ts("2026-12-08T16:00")),
            "after": (ts("2026-12-08T16:00"), ts("2026-12-08T20:00")),
        },
        "2026-12-09": {
            "night": (ts("2026-12-08T20:00"), ts("2026-12-09T04:00")),
            "pre": (ts("2026-12-09T04:00"), ts("2026-12-09T09:30")),
            "rth": (ts("2026-12-09T09:30"), ts("2026-12-09T16:00")),
            "after": (ts("2026-12-09T16:00"), ts("2026-12-09T20:00")),
        },
        "2026-12-10": {
            "night": (ts("2026-12-09T20:00"), ts("2026-12-10T04:00")),
            "pre": (ts("2026-12-10T04:00"), ts("2026-12-10T09:30")),
            "rth": (ts("2026-12-10T09:30"), ts("2026-12-10T16:00")),
            "after": (ts("2026-12-10T16:00"), ts("2026-12-10T20:00")),
        },
    }


@pytest.mark.parametrize("day", ["2026-12-07", "2026-12-10"])
def test_each_workday_has_no_session_gaps_or_overlaps(day):
    cells = forward.build_sessions(day, day)[day]
    ordered = [cells[name] for name in ("night", "pre", "rth", "after")]
    assert all(left[1] == right[0] for left, right in zip(ordered, ordered[1:]))


def cell(day, *, status="ok", fills=10, reward=2.5, net=-0.5, top10=0.25, places=10):
    return {
        "symbol": "AMD", "day": day, "session": "rth", "status": status,
        "fills": fills, "places": places, "reward": reward, "net": net,
        "notional": 200.0, "coverage": 1.0, "top10_share": top10, "hours": 6.5,
        "minute_rewards": [reward / 40] * 40,
    }


def test_gate_accepts_four_repeatable_days_and_reports_both_cost_multipliers():
    summary = forward.summarise([cell(f"2026-12-{day:02}") for day in range(7, 11)])[0]
    assert summary == {
        "symbol": "AMD", "session": "rth", "days": 4, "valid_days": 4,
        "fills": 40, "reward": pytest.approx(10.0), "net": pytest.approx(-2.0),
        "ratio2": pytest.approx(1.55), "adjusted_net2": pytest.approx(2.2),
        "adjusted_net27": pytest.approx(0.8), "top10_share": pytest.approx(0.0625),
        "longest_pass_streak": 4, "go": True,
    }


@pytest.mark.parametrize("bad_status", ["missing_input", "data_gap"])
def test_invalid_data_is_not_zero_pnl_and_breaks_the_consecutive_streak(bad_status):
    rows = [cell("2026-12-07"), cell("2026-12-08"),
            cell("2026-12-09", status=bad_status, fills=1000, reward=1000, net=-100, places=0),
            cell("2026-12-10")]
    assert forward.summarise(rows)[0] == {
        "symbol": "AMD", "session": "rth", "days": 4, "valid_days": 3,
        "fills": 30, "reward": pytest.approx(7.5), "net": pytest.approx(-1.5),
        "ratio2": pytest.approx(1.55), "adjusted_net2": pytest.approx(1.65),
        "adjusted_net27": pytest.approx(0.6), "top10_share": pytest.approx(1 / 12),
        "longest_pass_streak": 2, "go": False,
    }


def test_no_quotes_is_valid_but_not_a_pass_and_differs_from_zero_fills():
    no_quotes = cell("2026-12-07", status="no_quotes", fills=0, reward=0, net=0, top10=None, places=0)
    zero_fills = cell("2026-12-08", fills=0)
    summary = forward.summarise([no_quotes, zero_fills])[0]
    assert (forward.day_passes(no_quotes), forward.day_passes(zero_fills), summary["valid_days"],
            summary["fills"], summary["longest_pass_streak"], summary["go"]) == (False, True, 2, 0, 1, False)


def test_reward_by_minute_matches_existing_scorer_and_exposes_concentration():
    snapshots = [forward.RW.Snapshot(
        t, 100.0, {}, 2.0,
        (("buy", 4.0, 100.0), ("buy", 1.0, 100.0),
         ("sell", 4.0, 100.0), ("sell", 1.0, 100.0)), 1 / 60,
    ) for t in (60.0, 120.0, 180.0)]
    ours = {60.0: [("buy", 4.0, 100.0)], 120.0: [("sell", 4.0, 100.0)], 180.0: []}
    by_minute = forward.reward_by_minute(snapshots, ours, ours)
    # Each of two minutes gives one side 50% of the 85% band and the other side zero.
    expected = 6250 * 0.85 * 0.5 / 2 / (60 * 10080)
    assert (by_minute, sum(by_minute.values()), forward.RR.score(snapshots, ours, ours, 0.0),
            forward.top10_share(list(by_minute.values()))) == (
        {60: pytest.approx(expected), 120: pytest.approx(expected), 180: 0.0},
        pytest.approx(2 * expected), pytest.approx(2 * expected), pytest.approx(1.0),
    )


def test_ratio_one_point_five_is_inclusive():
    rows = [cell(f"2026-12-{day:02}", reward=1.5 / 0.62, top10=0.39) for day in range(7, 10)]
    assert forward.summarise(rows)[0]["go"] is True


def test_aggregate_concentration_exactly_forty_percent_fails_without_breaking_daily_streak():
    rows = []
    for day, total in zip(range(7, 10), (2.0, 1.5, 1.5)):
        # Day 1 supplies all ten global maxima: 2 / (2 + 1.5 + 1.5) = 40%.
        minute_rewards = [total / 10] * 10 + [0.0] * 90 if day == 7 else [total / 100] * 100
        rows.append(cell(f"2026-12-{day:02}", reward=total, net=-0.62 * total / 3,
                         top10=1.0) | {"minute_rewards": minute_rewards})
    summary = forward.summarise(rows)[0]
    assert (summary["longest_pass_streak"], summary["top10_share"], summary["go"]) == (
        3, pytest.approx(0.40), False,
    )


def test_thirty_fills_is_inclusive_but_twenty_nine_fails():
    boundary = [cell(f"2026-12-{day:02}", reward=1.5 / 0.62) for day in range(7, 10)]
    too_few = [dict(row, fills=9) for row in boundary]
    assert (forward.summarise(boundary)[0]["go"], forward.summarise(too_few)[0]["fills"],
            forward.summarise(too_few)[0]["go"]) == (True, 27, False)


def test_top10_ignores_zero_minutes_when_selecting_the_largest_contributions():
    assert forward.top10_share([10.0] + [0.0] * 10) == pytest.approx(1.0)


def test_written_cell_includes_adjusted_reward_and_net_per_hour(tmp_path, monkeypatch):
    monkeypatch.setattr(forward, "OUT", tmp_path)
    forward.write_outputs([cell("2026-12-07")])
    saved = json.loads((tmp_path / "results.json").read_text())[0]
    report = (tmp_path / "report.md").read_text()
    assert (saved["adjusted_reward"], saved["adjusted_net2_per_h"], saved["adjusted_net27_per_h"],
            saved["daily_pass"], "修正奖励" in report, "净额 x2/h" in report) == (
        pytest.approx(1.55), pytest.approx(0.55 / 6.5), pytest.approx(0.20 / 6.5), True, True, True,
    )


def test_concentration_is_an_aggregate_gate_not_an_extra_daily_gate():
    rows = [cell(f"2026-12-{day:02}", top10=1.0) for day in range(7, 11)]
    assert (all(forward.day_passes(row) for row in rows), forward.summarise(rows)[0]["go"]) == (True, True)


def test_aggregate_rejects_duplicate_days_instead_of_double_counting():
    with pytest.raises(AssertionError, match="duplicate day"):
        forward.summarise([cell("2026-12-07"), cell("2026-12-07")])

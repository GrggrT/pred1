"""Unit tests for the odds collector planning logic.

Inputs here are hand-written schedules/payload shapes that exercise the code
paths; they are not research data and no result in research/ depends on them.
"""

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from app.services import odds_collector as oc

UTC = timezone.utc
SLOTS = oc.parse_slots("1440:120:180,180:30:45,30:5:20")
S24, S3, S30 = SLOTS


def _t(day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 12, day, hour, minute, tzinfo=UTC)


def test_parse_slots_orders_and_validates():
    assert [s.offset_min for s in SLOTS] == [1440, 180, 30]
    assert oc.closing_slot(SLOTS) is S30
    with pytest.raises(ValueError):
        oc.parse_slots("30:5")
    with pytest.raises(ValueError):
        oc.parse_slots("30:5:30")  # lag must be < offset
    with pytest.raises(ValueError):
        oc.parse_slots("")


def test_slot_not_open_before_target_and_expires_after_lag():
    kickoff = _t(12, 15)
    assert oc.due_slots([kickoff], [], SLOTS, kickoff - timedelta(minutes=31)) == []
    assert oc.due_slots([kickoff], [], SLOTS, kickoff - timedelta(minutes=30)) == [(kickoff, S30)]
    assert oc.due_slots([kickoff], [], SLOTS, kickoff - timedelta(minutes=10)) == [(kickoff, S30)]
    # Window lost: never fetched after T-10m, never backfilled.
    assert oc.due_slots([kickoff], [], SLOTS, kickoff - timedelta(minutes=9)) == []
    assert oc.due_slots([kickoff], [], SLOTS, kickoff + timedelta(minutes=1)) == []


def test_covered_slot_is_not_due_again():
    kickoff = _t(12, 15)
    fetch = kickoff - timedelta(minutes=28)
    assert oc.due_slots([kickoff], [fetch], SLOTS, kickoff - timedelta(minutes=23)) == []


def test_one_call_serves_all_events_with_same_kickoff():
    kickoff = _t(12, 15)
    fetches = oc.simulate_fetches([kickoff] * 6, SLOTS, _t(10, 0), _t(12, 18))
    assert len(fetches) == 3  # T-24h, T-3h, T-30m once, not per event


def test_neighbouring_kickoffs_coalesce_on_early_slots_only():
    k1, k2 = _t(12, 15), _t(12, 16, 30)
    fetches = oc.simulate_fetches([k1, k2], SLOTS, _t(10, 0), _t(12, 18))
    # T-24h: one call (k2 is within the 120 min lead). T-3h: two. T-30m: two.
    assert len(fetches) == 5
    for kickoff in (k1, k2):
        for slot in SLOTS:
            assert any(slot.covers((kickoff - f).total_seconds() / 60) for f in fetches)


def test_no_fetch_is_ever_planned_after_kickoff_for_that_event():
    kickoff = _t(12, 15)
    fetches = oc.simulate_fetches([kickoff], SLOTS, _t(10, 0), _t(13, 0))
    assert all(f < kickoff for f in fetches)


def test_call_cost_is_markets_times_regions():
    assert oc.call_cost(["h2h"], ["eu"]) == 1
    assert oc.call_cost(["h2h", "totals"], ["eu", "uk"]) == 4


def test_budget_hard_reserve_blocks():
    d = oc.budget_decision(cost=1, remaining=5, spent_7d=0, days_left=10, is_closing=True,
                           hard_reserve=5, non_closing_share=0.6)
    assert not d.allowed and d.reason == "hard_reserve"


def test_budget_non_closing_capped_before_closing():
    # 310 credits over 31 days -> 70 per rolling week; non-closing cap 42.
    common = dict(cost=1, days_left=31, hard_reserve=5, non_closing_share=0.6)
    assert oc.budget_decision(remaining=270, spent_7d=40, is_closing=False, **common).allowed
    blocked = oc.budget_decision(remaining=268, spent_7d=42, is_closing=False, **common)
    assert not blocked.allowed and blocked.reason == "weekly_pace_non_closing"
    assert oc.budget_decision(remaining=268, spent_7d=42, is_closing=True, **common).allowed
    paced = oc.budget_decision(remaining=240, spent_7d=70, is_closing=True, **common)
    assert not paced.allowed and paced.reason == "weekly_pace_closing"


def test_budget_last_week_can_use_everything_but_reserve():
    d = oc.budget_decision(cost=1, remaining=40, spent_7d=60, days_left=3, is_closing=True,
                           hard_reserve=5, non_closing_share=0.6)
    assert d.allowed


def test_days_left_in_month():
    assert oc.days_left_in_month(_t(10, 12)) == 22
    assert oc.days_left_in_month(_t(31, 23, 59)) == 1


def test_parse_odds_rows_flattens_and_drops_bad_prices():
    fetched = _t(12, 14, 30)
    payload = [
        {
            "id": "ev1",
            "sport_key": "soccer_test",
            "commence_time": "2026-12-12T15:00:00Z",
            "home_team": "A",
            "away_team": "B",
            "bookmakers": [
                {
                    "key": "book1",
                    "last_update": "2026-12-12T14:25:00Z",
                    "markets": [
                        {
                            "key": "h2h",
                            "last_update": "2026-12-12T14:26:00Z",
                            "outcomes": [
                                {"name": "A", "price": 2.1},
                                {"name": "B", "price": 3.4},
                                {"name": "Draw", "price": None},
                                {"name": "Junk", "price": 1.0},
                            ],
                        },
                        {
                            "key": "totals",
                            "outcomes": [{"name": "Over", "price": 1.9, "point": 2.5}],
                        },
                    ],
                }
            ],
        },
        {"id": None, "commence_time": "2026-12-12T15:00:00Z"},
    ]
    rows = oc.parse_odds_rows(payload, fetched)
    assert len(rows) == 3
    assert {r["outcome_name"] for r in rows} == {"A", "B", "Over"}
    assert all(r["minutes_to_kickoff"] == 30 for r in rows)
    over = next(r for r in rows if r["outcome_name"] == "Over")
    assert over["point"] == Decimal("2.5") and over["price"] == Decimal("1.9")
    # market last_update falls back to the bookmaker one
    assert over["book_last_update"] == datetime(2026, 12, 12, 14, 25, tzinfo=UTC)
    assert [e["event_id"] for e in oc.parse_events(payload)] == ["ev1"]


def test_api_key_is_redacted_in_httpx_logs(caplog):
    import logging

    logger = logging.getLogger("httpx")
    with caplog.at_level(logging.INFO, logger="httpx"):
        logger.info('HTTP Request: %s %s "%s %d %s"', "GET",
                    "https://api.the-odds-api.com/v4/sports/x/odds?regions=eu&apiKey=SECRET123&markets=h2h",
                    "HTTP/1.1", 200, "OK")
    assert "SECRET123" not in caplog.text
    assert "apiKey=<redacted>" in caplog.text and "markets=h2h" in caplog.text

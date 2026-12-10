"""Dry-run planner for the odds collector: how many credits would a config cost?

Uses only the FREE endpoints of The Odds API (/sports, /events), so it spends
no credits. It simulates the collector's slot logic over the real upcoming
schedule and prints planned paid calls per sport key.

Usage (key from the environment, never on the command line):
    ODDS_API_KEY=... python scripts/odds_collector_plan.py --list-sports
    ODDS_API_KEY=... python scripts/odds_collector_plan.py \
        --sports soccer_england_league1,soccer_germany_liga3 --markets h2h --regions eu

The schedule is only known for the fixtures the provider already lists, so the
"per 30 days" figure is an extrapolation from that window and is labelled so.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from datetime import datetime, timedelta, timezone

import httpx

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.services import odds_collector as oc  # noqa: E402

DEFAULT_SLOTS = "1440:120:180,180:30:45,30:5:20"


async def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--list-sports", action="store_true", help="print active sport keys and exit")
    ap.add_argument("--sports", default=os.getenv("ODDS_COLLECTOR_SPORTS", ""))
    ap.add_argument("--markets", default=os.getenv("ODDS_COLLECTOR_MARKETS", "h2h"))
    ap.add_argument("--regions", default=os.getenv("ODDS_COLLECTOR_REGIONS", "eu"))
    ap.add_argument("--slots", default=os.getenv("ODDS_COLLECTOR_SLOTS", DEFAULT_SLOTS))
    ap.add_argument("--budget", type=int, default=int(os.getenv("ODDS_COLLECTOR_MONTHLY_CREDITS", "500")))
    args = ap.parse_args()

    key = (os.getenv("ODDS_API_KEY") or "").strip()
    if not key:
        print("ODDS_API_KEY is not set; nothing to do (no data is substituted).", file=sys.stderr)
        return 2

    now = datetime.now(timezone.utc)
    async with httpx.AsyncClient(timeout=20.0) as client:
        if args.list_sports:
            res = await oc.api_get(client, key, "/sports", {}, now)
            if not res.ok:
                print(f"/sports failed: {res.error}", file=sys.stderr)
                return 1
            for s in sorted(res.payload, key=lambda x: x.get("key", "")):
                print(f"{s.get('key'):50s} {s.get('title')}")
            print(f"\ncredits remaining (header): {res.credits_remaining}")
            return 0

        sports = [s.strip() for s in args.sports.split(",") if s.strip()]
        if not sports:
            print("no --sports given", file=sys.stderr)
            return 2
        slots = oc.parse_slots(args.slots)
        cost = oc.call_cost(args.markets.split(","), args.regions.split(","))
        total_calls = 0
        total_rate = 0.0
        print(f"slots={args.slots} markets={args.markets} regions={args.regions} cost/call={cost}\n")
        print(f"{'sport':42s} {'events':>6s} {'kickoffs':>8s} {'window_d':>8s} {'calls':>5s} {'credits':>7s} {'credits/30d*':>12s}")
        for sport in sports:
            res = await oc.api_get(client, key, f"/sports/{sport}/events", {"dateFormat": "iso"}, now)
            if not res.ok:
                print(f"{sport:42s} FAILED: {res.error}")
                return 1
            kickoffs = [e["commence_time"] for e in oc.parse_events(res.payload) if e["commence_time"] > now]
            if not kickoffs:
                print(f"{sport:42s} {0:6d}  (no upcoming events listed)")
                continue
            end = max(kickoffs)
            fetches = oc.simulate_fetches(kickoffs, slots, now, end)
            window_days = max((end - now) / timedelta(days=1), 1.0)
            rate30 = len(fetches) * cost / window_days * 30.0
            total_calls += len(fetches)
            total_rate += rate30
            print(
                f"{sport:42s} {len(kickoffs):6d} {len(set(kickoffs)):8d} {window_d(window_days):>8s} "
                f"{len(fetches):5d} {len(fetches) * cost:7d} {rate30:12.0f}"
            )
        print(f"\nplanned credits over listed fixtures: {total_calls * cost}")
        print(f"*extrapolated credits per 30 days: {total_rate:.0f} (budget {args.budget})")
        if total_rate > args.budget * 0.8:
            print("WARNING: above 80% of the budget; drop a league, a market or the T-3h slot.")
    return 0


def window_d(days: float) -> str:
    return f"{days:.1f}"


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))

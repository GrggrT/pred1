"""collect_odds: kickoff-relative odds snapshots into oc_* tables.

Runs every few minutes; makes a paid call only when a snapshot slot
(e.g. T-24h, T-3h, T-30m before a kickoff) is open and not yet covered.
See research/collector.md for the design and its limits.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta

import httpx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.logger import get_logger
from app.core.timeutils import utcnow
from app.services import odds_collector as oc

log = get_logger("jobs.collect_odds")

_FATAL_STATUSES = {401, 403, 429}
_EVENTS_RETRY_MINUTES = 30
_ODDS_RETRY_MINUTES = 10


def _csv(raw: str) -> list[str]:
    return [p.strip() for p in (raw or "").split(",") if p.strip()]


async def _record_request(
    session: AsyncSession,
    res: oc.ApiResult,
    sport_key: str,
    *,
    n_events: int | None = None,
    n_odds_rows: int | None = None,
    trigger_slots: list | None = None,
) -> int:
    store_raw = bool(settings.odds_collector_store_raw)
    row = (
        await session.execute(
            text(
                """
                INSERT INTO oc_requests (
                  provider, endpoint, sport_key, params, requested_at, http_status, ok, error,
                  credits_last, credits_used, credits_remaining, n_events, n_odds_rows,
                  trigger_slots, body_sha256, body
                ) VALUES (
                  :provider, :endpoint, :sport_key, CAST(:params AS jsonb), :requested_at, :http_status, :ok, :error,
                  :credits_last, :credits_used, :credits_remaining, :n_events, :n_odds_rows,
                  CAST(:trigger_slots AS jsonb), :body_sha256, :body
                ) RETURNING id
                """
            ),
            {
                "provider": oc.PROVIDER,
                "endpoint": res.endpoint.rsplit("/", 1)[-1],
                "sport_key": sport_key,
                "params": json.dumps(res.params, sort_keys=True),
                "requested_at": res.requested_at,
                "http_status": res.http_status,
                "ok": res.ok,
                "error": res.error,
                "credits_last": res.credits_last,
                "credits_used": res.credits_used,
                "credits_remaining": res.credits_remaining,
                "n_events": n_events,
                "n_odds_rows": n_odds_rows,
                "trigger_slots": json.dumps(trigger_slots) if trigger_slots is not None else None,
                "body_sha256": oc.body_sha256(res.body) if res.body else None,
                "body": res.body.decode("utf-8", errors="replace") if (store_raw and res.ok) else None,
            },
        )
    ).first()
    return int(row.id)


async def _upsert_events(session: AsyncSession, events: list[dict], sport_key: str, seen_at: datetime) -> None:
    for ev in events:
        await session.execute(
            text(
                """
                INSERT INTO oc_events (
                  provider, event_id, sport_key, commence_time, first_commence_time,
                  home_team, away_team, first_seen_at, last_seen_at
                ) VALUES (
                  :provider, :event_id, :sport_key, :commence_time, :commence_time,
                  :home_team, :away_team, :seen_at, :seen_at
                )
                ON CONFLICT (provider, event_id) DO UPDATE SET
                  commence_time = EXCLUDED.commence_time,
                  home_team = EXCLUDED.home_team,
                  away_team = EXCLUDED.away_team,
                  last_seen_at = EXCLUDED.last_seen_at
                """
            ),
            {
                "provider": oc.PROVIDER,
                "event_id": ev["event_id"],
                "sport_key": ev.get("sport_key") or sport_key,
                "commence_time": ev["commence_time"],
                "home_team": ev.get("home_team"),
                "away_team": ev.get("away_team"),
                "seen_at": seen_at,
            },
        )


async def _insert_odds(session: AsyncSession, request_id: int, rows: list[dict]) -> None:
    if not rows:
        return
    await session.execute(
        text(
            """
            INSERT INTO oc_odds (
              request_id, provider, event_id, fetched_at, minutes_to_kickoff,
              bookmaker_key, market_key, outcome_name, point, price, book_last_update
            ) VALUES (
              :request_id, :provider, :event_id, :fetched_at, :minutes_to_kickoff,
              :bookmaker_key, :market_key, :outcome_name, :point, :price, :book_last_update
            )
            """
        ),
        [{**r, "request_id": request_id, "provider": oc.PROVIDER} for r in rows],
    )


async def _last_request_times(session: AsyncSession, sport_key: str, endpoint: str):
    row = (
        await session.execute(
            text(
                """
                SELECT max(requested_at) FILTER (WHERE ok) AS last_ok,
                       max(requested_at) AS last_any
                FROM oc_requests
                WHERE provider = :p AND sport_key = :s AND endpoint = :e
                """
            ),
            {"p": oc.PROVIDER, "s": sport_key, "e": endpoint},
        )
    ).first()
    return (row.last_ok, row.last_any) if row else (None, None)


async def _credits_state(session: AsyncSession, now: datetime, monthly_credits: int) -> tuple[int, int]:
    """Return (remaining, spent_7d). Header value wins; ledger is the fallback."""
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    hdr = (
        await session.execute(
            text(
                """
                SELECT credits_remaining FROM oc_requests
                WHERE provider = :p AND credits_remaining IS NOT NULL AND requested_at >= :ms
                ORDER BY requested_at DESC LIMIT 1
                """
            ),
            {"p": oc.PROVIDER, "ms": month_start},
        )
    ).first()
    sums = (
        await session.execute(
            text(
                """
                SELECT
                  COALESCE(SUM(credits_last) FILTER (WHERE requested_at >= :ms), 0) AS spent_month,
                  COALESCE(SUM(credits_last) FILTER (WHERE requested_at >= :w), 0) AS spent_7d
                FROM oc_requests
                WHERE provider = :p AND endpoint = 'odds' AND ok
                """
            ),
            {"p": oc.PROVIDER, "ms": month_start, "w": now - timedelta(days=7)},
        )
    ).first()
    remaining = int(hdr.credits_remaining) if hdr else int(monthly_credits) - int(sums.spent_month)
    return remaining, int(sums.spent_7d)


async def run(session: AsyncSession) -> dict:
    if not settings.odds_collector_enabled:
        return {"skipped": "ODDS_COLLECTOR_ENABLED=false"}
    api_key = (settings.odds_api_key or "").strip()
    if not api_key:
        return {"skipped": "ODDS_API_KEY is empty"}
    sports = _csv(settings.odds_collector_sports)
    if not sports:
        return {"skipped": "ODDS_COLLECTOR_SPORTS is empty"}

    slots = oc.parse_slots(settings.odds_collector_slots)
    closing = oc.closing_slot(slots)
    markets = _csv(settings.odds_collector_markets)
    regions = _csv(settings.odds_collector_regions)
    cost = oc.call_cost(markets, regions)
    max_span = timedelta(minutes=max(s.offset_min + s.lead_min for s in slots))
    refresh_after = timedelta(hours=float(settings.odds_collector_events_refresh_hours))

    result: dict = {"calls": [], "skipped_budget": [], "errors": []}

    async with httpx.AsyncClient(timeout=20.0) as client:
        for sport in sports:
            now = utcnow()

            # 1) Event schedule from the free /events endpoint.
            last_ok, last_any = await _last_request_times(session, sport, "events")
            stale = last_ok is None or (now - last_ok) > refresh_after
            cooled = last_any is None or (now - last_any) > timedelta(minutes=_EVENTS_RETRY_MINUTES)
            if stale and cooled:
                res = await oc.api_get(client, api_key, f"/sports/{sport}/events", {"dateFormat": "iso"}, now)
                events = oc.parse_events(res.payload) if res.ok else []
                await _record_request(session, res, sport, n_events=len(events) if res.ok else None)
                if res.ok:
                    await _upsert_events(session, events, sport, now)
                await session.commit()
                if not res.ok:
                    result["errors"].append({"sport": sport, "endpoint": "events", "error": res.error})
                    if res.http_status in _FATAL_STATUSES:
                        break
                    continue

            # 2) Which slots are open and not yet covered?
            kick_rows = (
                await session.execute(
                    text(
                        """
                        SELECT DISTINCT commence_time FROM oc_events
                        WHERE provider = :p AND sport_key = :s
                          AND commence_time > :now AND commence_time <= :until
                        """
                    ),
                    {"p": oc.PROVIDER, "s": sport, "now": now, "until": now + max_span},
                )
            ).all()
            kickoffs = [r.commence_time for r in kick_rows]
            if not kickoffs:
                continue
            fetch_rows = (
                await session.execute(
                    text(
                        """
                        SELECT requested_at FROM oc_requests
                        WHERE provider = :p AND sport_key = :s AND endpoint = 'odds' AND ok
                          AND requested_at >= :since
                        """
                    ),
                    {"p": oc.PROVIDER, "s": sport, "since": now - max_span},
                )
            ).all()
            due = oc.due_slots(kickoffs, [r.requested_at for r in fetch_rows], slots, now)
            if not due:
                continue

            odds_ok_last, last_odds_any = await _last_request_times(session, sport, "odds")
            if (
                last_odds_any is not None
                and (odds_ok_last is None or odds_ok_last < last_odds_any)
                and (now - last_odds_any) < timedelta(minutes=_ODDS_RETRY_MINUTES)
            ):
                continue  # last attempt failed moments ago: back off

            # 3) Budget guard.
            is_closing = any(slot == closing for _, slot in due)
            remaining, spent_7d = await _credits_state(session, now, int(settings.odds_collector_monthly_credits))
            decision = oc.budget_decision(
                cost=cost,
                remaining=remaining,
                spent_7d=spent_7d,
                days_left=oc.days_left_in_month(now),
                is_closing=is_closing,
                hard_reserve=int(settings.odds_collector_hard_reserve),
                non_closing_share=float(settings.odds_collector_non_closing_share),
            )
            trigger = [{"kickoff": k.isoformat(), "offset_min": s.offset_min} for k, s in due]
            if not decision.allowed:
                log.warning(
                    "collect_odds_budget_skip sport=%s reason=%s remaining=%s spent_7d=%s",
                    sport, decision.reason, remaining, spent_7d,
                )
                result["skipped_budget"].append({"sport": sport, "reason": decision.reason, "slots": trigger})
                continue

            # 4) The paid call.
            params = {
                "regions": ",".join(regions),
                "markets": ",".join(markets),
                "oddsFormat": "decimal",
                "dateFormat": "iso",
            }
            res = await oc.api_get(client, api_key, f"/sports/{sport}/odds", params, now)
            if res.ok:
                events = oc.parse_events(res.payload)
                rows = oc.parse_odds_rows(res.payload, now)
                # Empty responses are free per the provider docs; a non-empty one
                # without a cost header is booked at the computed cost.
                if res.credits_last is None:
                    res.credits_last = cost if events else 0
                req_id = await _record_request(
                    session, res, sport, n_events=len(events), n_odds_rows=len(rows), trigger_slots=trigger
                )
                await _upsert_events(session, events, sport, now)
                await _insert_odds(session, req_id, rows)
                result["calls"].append(
                    {"sport": sport, "events": len(events), "odds_rows": len(rows),
                     "credits_remaining": res.credits_remaining, "slots": trigger}
                )
            else:
                await _record_request(session, res, sport, trigger_slots=trigger)
                result["errors"].append({"sport": sport, "endpoint": "odds", "error": res.error})
            await session.commit()
            if not res.ok and res.http_status in _FATAL_STATUSES:
                break

    log.info(
        "collect_odds_done calls=%s skipped_budget=%s errors=%s",
        len(result["calls"]), len(result["skipped_budget"]), len(result["errors"]),
    )
    return result

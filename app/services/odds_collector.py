"""Kickoff-relative odds snapshot collector (The Odds API, free plan).

Pure planning logic lives here so it can be unit-tested without network or DB:

- Slot: a target "minutes before kickoff" with a tolerance window.
- One GET /odds call per sport key returns every upcoming event of that league,
  so one call can satisfy slots of several events at once (coalescing).
- Budget guard: free plan is counted in credits (markets x regions per call),
  the `x-requests-remaining` response header is the source of truth.

Nothing in this module invents data: on any API failure the caller records the
failed request and stores no odds rows.
"""

from __future__ import annotations

import calendar
import hashlib
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Iterable, Optional, Sequence

import httpx

PROVIDER = "the_odds_api"
BASE_URL = "https://api.the-odds-api.com/v4"


# --------------------------------------------------------------------------
# Slots
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class Slot:
    """Snapshot target relative to kickoff.

    offset_min: target minutes before kickoff.
    lead_min:   a fetch made up to this many minutes BEFORE the target still
                counts (lets one call serve neighbouring kickoffs).
    lag_min:    the collector may fire up to this many minutes AFTER the target;
                later than that the slot is lost (never backfilled).
    """

    offset_min: int
    lead_min: int
    lag_min: int

    def covers(self, minutes_to_kickoff: float) -> bool:
        """True if a fetch taken this many minutes before kickoff satisfies the slot."""
        return (self.offset_min - self.lag_min) <= minutes_to_kickoff <= (self.offset_min + self.lead_min)

    def is_open(self, minutes_to_kickoff: float) -> bool:
        """True if the collector should fire now (target reached, window not expired)."""
        return (self.offset_min - self.lag_min) <= minutes_to_kickoff <= self.offset_min


def parse_slots(raw: str) -> list[Slot]:
    """Parse "1440:120:180,180:30:45,30:5:20" (offset:lead:lag, minutes)."""
    slots: list[Slot] = []
    for part in (raw or "").split(","):
        part = part.strip()
        if not part:
            continue
        bits = part.split(":")
        if len(bits) != 3:
            raise ValueError(f"bad slot spec {part!r}; expected offset:lead:lag")
        offset, lead, lag = (int(b) for b in bits)
        if offset <= 0 or lead < 0 or lag <= 0 or lag >= offset:
            raise ValueError(f"bad slot spec {part!r}; need offset>0, lead>=0, 0<lag<offset")
        slots.append(Slot(offset, lead, lag))
    if not slots:
        raise ValueError("no slots configured")
    return sorted(slots, key=lambda s: s.offset_min, reverse=True)


def closing_slot(slots: Sequence[Slot]) -> Slot:
    """The slot nearest to kickoff: used as the closing-line proxy (an assumption)."""
    return min(slots, key=lambda s: s.offset_min)


def _minutes_between(later: datetime, earlier: datetime) -> float:
    return (later - earlier).total_seconds() / 60.0


def due_slots(
    kickoffs: Iterable[datetime],
    fetch_times: Sequence[datetime],
    slots: Sequence[Slot],
    now: datetime,
) -> list[tuple[datetime, Slot]]:
    """Return (kickoff, slot) pairs that are open now and not yet covered.

    kickoffs:    kickoff times of upcoming events of ONE sport key.
    fetch_times: times of earlier successful /odds calls for that sport key.
    """
    out: list[tuple[datetime, Slot]] = []
    for kickoff in sorted(set(kickoffs)):
        m_now = _minutes_between(kickoff, now)
        if m_now <= 0:
            continue
        for slot in slots:
            if not slot.is_open(m_now):
                continue
            if any(slot.covers(_minutes_between(kickoff, f)) for f in fetch_times):
                continue
            out.append((kickoff, slot))
    return out


def simulate_fetches(
    kickoffs: Iterable[datetime],
    slots: Sequence[Slot],
    start: datetime,
    end: datetime,
    tick_minutes: int = 5,
) -> list[datetime]:
    """Simulate collector ticks for one sport key; return planned fetch times.

    Used to size the configuration against the credit budget BEFORE spending
    credits (the event schedule itself comes from the free /events endpoint).
    """
    ks = sorted(set(kickoffs))
    fetches: list[datetime] = []
    now = start
    step = timedelta(minutes=tick_minutes)
    while now <= end:
        if due_slots(ks, fetches, slots, now):
            fetches.append(now)
        now += step
    return fetches


# --------------------------------------------------------------------------
# Budget
# --------------------------------------------------------------------------

def call_cost(markets: Sequence[str], regions: Sequence[str]) -> int:
    """GET /odds quota cost: 1 per region per market (official v4 guide)."""
    return max(1, len(markets)) * max(1, len(regions))


def days_left_in_month(now: datetime) -> int:
    """Calendar days left in the current UTC month, including today.

    ASSUMPTION: the provider resets the quota on a calendar-month boundary.
    If it does not, pacing is off but the hard stop still relies on the
    `x-requests-remaining` header, so the quota cannot be overspent.
    """
    now = now.astimezone(timezone.utc)
    last_day = calendar.monthrange(now.year, now.month)[1]
    return last_day - now.day + 1


@dataclass(frozen=True)
class BudgetDecision:
    allowed: bool
    reason: str
    allowance_7d: float


def budget_decision(
    *,
    cost: int,
    remaining: int,
    spent_7d: int,
    days_left: int,
    is_closing: bool,
    hard_reserve: int,
    non_closing_share: float,
) -> BudgetDecision:
    """Decide whether a paid call may be made now.

    remaining: credits left this month (from the last response header).
    spent_7d:  credits spent in the trailing 7 days.
    Rule (fixed, see research/decisions.md):
      1. Never go below `hard_reserve` credits.
      2. Rolling 7-day allowance = (remaining + spent_7d) * min(1, 7 / days_left).
      3. Closing-proxy slots may use 100% of the allowance, earlier slots only
         `non_closing_share` of it, so early snapshots cannot starve closing ones.
    """
    days_left = max(1, int(days_left))
    allowance = (remaining + spent_7d) * min(1.0, 7.0 / days_left)
    if remaining - cost < hard_reserve:
        return BudgetDecision(False, "hard_reserve", allowance)
    cap = allowance if is_closing else allowance * non_closing_share
    if spent_7d + cost > cap:
        return BudgetDecision(False, "weekly_pace_closing" if is_closing else "weekly_pace_non_closing", allowance)
    return BudgetDecision(True, "ok", allowance)


# --------------------------------------------------------------------------
# Response parsing
# --------------------------------------------------------------------------

def parse_iso(value: str | None) -> Optional[datetime]:
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)


def body_sha256(body: bytes) -> str:
    return hashlib.sha256(body).hexdigest()


def parse_events(payload: list[dict]) -> list[dict]:
    """Extract event identity rows from an /events or /odds payload."""
    rows: list[dict] = []
    for ev in payload:
        kickoff = parse_iso(ev.get("commence_time"))
        if not ev.get("id") or kickoff is None:
            continue
        rows.append(
            {
                "event_id": str(ev["id"]),
                "sport_key": ev.get("sport_key"),
                "commence_time": kickoff,
                "home_team": ev.get("home_team"),
                "away_team": ev.get("away_team"),
            }
        )
    return rows


def parse_odds_rows(payload: list[dict], fetched_at: datetime) -> list[dict]:
    """Flatten an /odds payload into one row per bookmaker/market/outcome.

    Rows with a missing or non-numeric price are dropped, never filled in.
    """
    rows: list[dict] = []
    for ev in payload:
        kickoff = parse_iso(ev.get("commence_time"))
        if not ev.get("id") or kickoff is None:
            continue
        minutes_to_kickoff = round(_minutes_between(kickoff, fetched_at), 2)
        for bm in ev.get("bookmakers") or []:
            bm_updated = parse_iso(bm.get("last_update"))
            for mk in bm.get("markets") or []:
                mk_updated = parse_iso(mk.get("last_update")) or bm_updated
                for oc in mk.get("outcomes") or []:
                    try:
                        price = Decimal(str(oc.get("price")))
                    except (InvalidOperation, TypeError):
                        continue
                    if price <= 1:
                        continue
                    point = oc.get("point")
                    rows.append(
                        {
                            "event_id": str(ev["id"]),
                            "fetched_at": fetched_at,
                            "minutes_to_kickoff": minutes_to_kickoff,
                            "bookmaker_key": bm.get("key"),
                            "market_key": mk.get("key"),
                            "outcome_name": oc.get("name"),
                            "point": Decimal(str(point)) if point is not None else None,
                            "price": price,
                            "book_last_update": mk_updated,
                        }
                    )
    return rows


def header_int(headers: httpx.Headers, name: str) -> Optional[int]:
    raw = headers.get(name)
    if raw is None:
        return None
    try:
        return int(float(raw))
    except ValueError:
        return None


# --------------------------------------------------------------------------
# HTTP client (the API key is passed as a query parameter and is never logged
# or stored: only the key-free params go to the request ledger)
# --------------------------------------------------------------------------

_API_KEY_RE = re.compile(r"(apiKey=)[^&\s\"']+")


class _RedactApiKeyFilter(logging.Filter):
    """httpx logs full request URLs at INFO; strip the apiKey query value."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple) and any("apiKey=" in str(a) for a in record.args):
            record.args = tuple(
                _API_KEY_RE.sub(r"\1<redacted>", str(a)) if "apiKey=" in str(a) else a for a in record.args
            )
        if isinstance(record.msg, str) and "apiKey=" in record.msg:
            record.msg = _API_KEY_RE.sub(r"\1<redacted>", record.msg)
        return True


logging.getLogger("httpx").addFilter(_RedactApiKeyFilter())


@dataclass
class ApiResult:
    endpoint: str
    params: dict
    requested_at: datetime
    http_status: Optional[int]
    body: bytes
    payload: Optional[list]
    credits_last: Optional[int]
    credits_used: Optional[int]
    credits_remaining: Optional[int]
    error: Optional[str]

    @property
    def ok(self) -> bool:
        return self.error is None and self.http_status == 200 and isinstance(self.payload, list)


async def api_get(
    client: httpx.AsyncClient,
    api_key: str,
    endpoint: str,
    params: dict,
    now: datetime,
) -> ApiResult:
    """One GET; never raises, never retries (a retry could double-spend credits)."""
    url = f"{BASE_URL}{endpoint}"
    try:
        resp = await client.get(url, params={**params, "apiKey": api_key})
    except httpx.HTTPError as exc:
        return ApiResult(endpoint, params, now, None, b"", None, None, None, None, f"transport:{type(exc).__name__}")
    payload = None
    error = None
    if resp.status_code == 200:
        try:
            payload = resp.json()
            if not isinstance(payload, list):
                error = "unexpected_payload_shape"
                payload = None
        except ValueError:
            error = "invalid_json"
    else:
        error = f"http_{resp.status_code}"
    return ApiResult(
        endpoint=endpoint,
        params=params,
        requested_at=now,
        http_status=resp.status_code,
        body=resp.content,
        payload=payload,
        credits_last=header_int(resp.headers, "x-requests-last"),
        credits_used=header_int(resp.headers, "x-requests-used"),
        credits_remaining=header_int(resp.headers, "x-requests-remaining"),
        error=error,
    )

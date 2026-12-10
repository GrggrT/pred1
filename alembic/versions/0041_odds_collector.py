"""Odds collector: kickoff-relative line snapshots from a free odds API.

Revision ID: 0041_odds_collector
Revises: 0040_news_seo_fields
Create Date: 2026-12-10
"""

from alembic import op


revision = "0041_odds_collector"
down_revision = "0040_news_seo_fields"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Ledger of every HTTP call: credit accounting + raw body with checksum.
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS oc_requests (
          id BIGSERIAL PRIMARY KEY,
          provider TEXT NOT NULL,
          endpoint TEXT NOT NULL,
          sport_key TEXT,
          params JSONB NOT NULL DEFAULT '{}'::jsonb,
          requested_at TIMESTAMPTZ NOT NULL,
          http_status INTEGER,
          ok BOOLEAN NOT NULL DEFAULT FALSE,
          error TEXT,
          credits_last INTEGER,
          credits_used INTEGER,
          credits_remaining INTEGER,
          n_events INTEGER,
          n_odds_rows INTEGER,
          trigger_slots JSONB,
          body_sha256 TEXT,
          body TEXT
        )
        """
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_oc_requests_sport_time "
        "ON oc_requests (provider, sport_key, endpoint, requested_at DESC)"
    )

    op.execute(
        """
        CREATE TABLE IF NOT EXISTS oc_events (
          provider TEXT NOT NULL,
          event_id TEXT NOT NULL,
          sport_key TEXT NOT NULL,
          commence_time TIMESTAMPTZ NOT NULL,
          first_commence_time TIMESTAMPTZ NOT NULL,
          home_team TEXT,
          away_team TEXT,
          first_seen_at TIMESTAMPTZ NOT NULL,
          last_seen_at TIMESTAMPTZ NOT NULL,
          PRIMARY KEY (provider, event_id)
        )
        """
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_oc_events_sport_kickoff "
        "ON oc_events (provider, sport_key, commence_time)"
    )

    # Long format: one row per snapshot x bookmaker x market x outcome.
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS oc_odds (
          id BIGSERIAL PRIMARY KEY,
          request_id BIGINT NOT NULL REFERENCES oc_requests(id) ON DELETE CASCADE,
          provider TEXT NOT NULL,
          event_id TEXT NOT NULL,
          fetched_at TIMESTAMPTZ NOT NULL,
          minutes_to_kickoff NUMERIC(10,2) NOT NULL,
          bookmaker_key TEXT NOT NULL,
          market_key TEXT NOT NULL,
          outcome_name TEXT NOT NULL,
          point NUMERIC(8,3),
          price NUMERIC(10,4) NOT NULL,
          book_last_update TIMESTAMPTZ
        )
        """
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_oc_odds_event_book_market_time "
        "ON oc_odds (provider, event_id, bookmaker_key, market_key, fetched_at)"
    )
    op.execute("CREATE INDEX IF NOT EXISTS idx_oc_odds_request ON oc_odds (request_id)")


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS oc_odds")
    op.execute("DROP TABLE IF EXISTS oc_events")
    op.execute("DROP TABLE IF EXISTS oc_requests")

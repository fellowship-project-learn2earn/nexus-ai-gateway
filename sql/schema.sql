-- Baalebos AI Gateway -- key store. Safe to run repeatedly (idempotent),
-- and safe to run on top of the earlier version of this table.

CREATE TABLE IF NOT EXISTS api_keys (
    id                  SERIAL PRIMARY KEY,
    api_key             TEXT UNIQUE NOT NULL,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    daily_limit         INTEGER NOT NULL DEFAULT 50,
    daily_request_count INTEGER NOT NULL DEFAULT 0,
    last_request_date   DATE NOT NULL DEFAULT CURRENT_DATE,
    total_request_count INTEGER NOT NULL DEFAULT 0
);

ALTER TABLE api_keys ADD COLUMN IF NOT EXISTS is_team        BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE api_keys ADD COLUMN IF NOT EXISTS signup_ip_hash TEXT;
ALTER TABLE api_keys ADD COLUMN IF NOT EXISTS label          TEXT;

CREATE INDEX IF NOT EXISTS idx_api_keys_signup_ip ON api_keys (signup_ip_hash, created_at);

-- Covers the global-cap aggregate in check_key_and_quota.sql
-- (SUM(daily_request_count) WHERE last_request_date = CURRENT_DATE AND is_team = FALSE),
-- so it reads today's public rows from the index instead of scanning the table.
CREATE INDEX IF NOT EXISTS idx_api_keys_public_usage
    ON api_keys (last_request_date) INCLUDE (daily_request_count)
    WHERE is_team = FALSE;

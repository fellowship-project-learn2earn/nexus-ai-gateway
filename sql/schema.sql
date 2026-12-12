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

-- ---- Hashed keys --------------------------------------------------------------------------------------
-- Keys are looked up by api_key_hash = sha256(key) (lowercase hex). New keys (blb_<8 hex>_<64 hex>) are stored
-- only as that hash plus a display prefix; the plaintext column is kept, nullable, for keys issued before this
-- change until sql/scrub_plaintext_keys.sql is run (see docs/OPERATIONS.md, "Hashed keys").
ALTER TABLE api_keys ADD COLUMN IF NOT EXISTS api_key_hash TEXT;
ALTER TABLE api_keys ADD COLUMN IF NOT EXISTS key_prefix   TEXT;
ALTER TABLE api_keys ALTER COLUMN api_key DROP NOT NULL;

-- Anything that still writes a plaintext key (code from before this change, or an admin INSERT/UPDATE) gets its
-- hash filled in, so lookups by hash find it. Created only if missing: sql/scrub_plaintext_keys.sql replaces it
-- with a version that also discards the plaintext, and re-running this file must not undo that.
DO $do$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_proc WHERE proname = 'api_keys_hash_plaintext') THEN
    CREATE FUNCTION api_keys_hash_plaintext() RETURNS trigger LANGUAGE plpgsql AS $fn$
    BEGIN
      IF NEW.api_key IS NOT NULL THEN
        NEW.api_key_hash := encode(sha256(convert_to(NEW.api_key, 'UTF8')), 'hex');
        NEW.key_prefix   := COALESCE(NEW.key_prefix,
                             left(NEW.api_key, CASE WHEN NEW.api_key LIKE 'blb\_%' THEN 12 ELSE 8 END));
      END IF;
      RETURN NEW;
    END $fn$;
  END IF;
END $do$;
DROP TRIGGER IF EXISTS trg_api_keys_hash_plaintext ON api_keys;
CREATE TRIGGER trg_api_keys_hash_plaintext
    BEFORE INSERT OR UPDATE OF api_key ON api_keys
    FOR EACH ROW EXECUTE FUNCTION api_keys_hash_plaintext();

-- Backfill keys issued before this change (a no-op once done).
UPDATE api_keys
   SET api_key_hash = encode(sha256(convert_to(api_key, 'UTF8')), 'hex'),
       key_prefix   = COALESCE(key_prefix, left(api_key, 8))
 WHERE api_key IS NOT NULL AND api_key_hash IS NULL;

CREATE UNIQUE INDEX IF NOT EXISTS idx_api_keys_hash ON api_keys (api_key_hash);

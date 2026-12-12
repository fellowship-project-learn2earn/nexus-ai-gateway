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

-- ---- Public daily usage counter -----------------------------------------------------------------------
-- The global cap (PUBLIC_DAILY_CAP) is checked against public_usage instead of SUM()ing api_keys on every
-- request: check_key_and_quota.sql reads at most 64 rows by primary key, however many keys there are.
-- The rule kept here: for every day D, SUM(used) over D's shards equals
--   SUM(daily_request_count) FROM api_keys WHERE last_request_date = D AND NOT is_team
-- which is exactly what the earlier statement computed. A trigger keeps it on every write to api_keys, so
-- code still running the earlier statement, admin edits, deletes and truncates all keep it right. Each key
-- writes to its own shard (id % 64), so requests on different keys rarely touch the same counter row.
CREATE TABLE IF NOT EXISTS public_usage (
    day   DATE    NOT NULL,
    shard INTEGER NOT NULL,
    used  BIGINT  NOT NULL DEFAULT 0,
    PRIMARY KEY (day, shard)
);

CREATE OR REPLACE FUNCTION api_keys_track_public_usage() RETURNS trigger LANGUAGE plpgsql AS $fn$
BEGIN
  IF TG_OP = 'TRUNCATE' THEN
    DELETE FROM public_usage;
    RETURN NULL;
  END IF;
  -- The common case, one request counted: same day, same key, same visibility -> one upsert of the change.
  IF TG_OP = 'UPDATE' AND OLD.last_request_date = NEW.last_request_date
     AND OLD.is_team = NEW.is_team AND OLD.id = NEW.id THEN
    IF NOT NEW.is_team AND NEW.daily_request_count <> OLD.daily_request_count THEN
      INSERT INTO public_usage AS u (day, shard, used)
      VALUES (NEW.last_request_date, NEW.id % 64, NEW.daily_request_count - OLD.daily_request_count)
      ON CONFLICT (day, shard) DO UPDATE SET used = u.used + EXCLUDED.used;
    END IF;
    RETURN NULL;
  END IF;
  -- Anything else (first request of a day, admin edits, insert, delete): take the old row out, put the new in.
  IF TG_OP IN ('UPDATE', 'DELETE') AND NOT OLD.is_team AND OLD.daily_request_count <> 0 THEN
    INSERT INTO public_usage AS u (day, shard, used)
    VALUES (OLD.last_request_date, OLD.id % 64, -OLD.daily_request_count)
    ON CONFLICT (day, shard) DO UPDATE SET used = u.used + EXCLUDED.used;
  END IF;
  IF TG_OP IN ('UPDATE', 'INSERT') AND NOT NEW.is_team AND NEW.daily_request_count <> 0 THEN
    INSERT INTO public_usage AS u (day, shard, used)
    VALUES (NEW.last_request_date, NEW.id % 64, NEW.daily_request_count)
    ON CONFLICT (day, shard) DO UPDATE SET used = u.used + EXCLUDED.used;
  END IF;
  RETURN NULL;
END $fn$;

-- Install the triggers and (re)build the counters in one transaction, holding off writers to api_keys for
-- the few milliseconds it takes, so no request is counted twice or missed. Re-running this file resyncs them.
BEGIN;
LOCK TABLE api_keys IN SHARE ROW EXCLUSIVE MODE;
DROP TRIGGER IF EXISTS trg_api_keys_public_usage ON api_keys;
CREATE TRIGGER trg_api_keys_public_usage
    AFTER INSERT OR DELETE OR UPDATE OF daily_request_count, last_request_date, is_team ON api_keys
    FOR EACH ROW EXECUTE FUNCTION api_keys_track_public_usage();
DROP TRIGGER IF EXISTS trg_api_keys_public_usage_truncate ON api_keys;
CREATE TRIGGER trg_api_keys_public_usage_truncate
    AFTER TRUNCATE ON api_keys
    FOR EACH STATEMENT EXECUTE FUNCTION api_keys_track_public_usage();
DELETE FROM public_usage;
INSERT INTO public_usage (day, shard, used)
SELECT last_request_date, id % 64, SUM(daily_request_count)
  FROM api_keys
 WHERE NOT is_team AND daily_request_count <> 0
 GROUP BY 1, 2;
COMMIT;

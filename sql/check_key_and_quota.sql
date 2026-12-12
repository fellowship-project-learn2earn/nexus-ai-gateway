-- $1 = presented x-api-key, $2 = global daily cap for non-team keys.
-- One atomic statement: validates the key, enforces the per-key and
-- global daily limits, and increments the counters. Always returns
-- exactly one row: allowed (0/1) and known (does the key exist at all,
-- used to tell 401 from 429).
-- Keys are stored hashed: the presented key is hashed here and looked up
-- by api_key_hash, so no plaintext key needs to exist in the table.
-- Cost is constant: one index lookup by hash and one read of today's public_usage counter rows. The global
-- cap stays soft: concurrent requests read the counter before any of them commits, so it can overshoot by a few.
WITH presented AS (
  SELECT encode(sha256(convert_to($1::text, 'UTF8')), 'hex') AS hash
),
usage AS (
  -- Today's public requests: at most 64 counter rows, kept by a trigger on api_keys (sql/schema.sql).
  SELECT COALESCE(SUM(used), 0) AS used
  FROM public_usage
  WHERE day = CURRENT_DATE
),
bumped AS (
  UPDATE api_keys k
  SET daily_request_count = CASE WHEN k.last_request_date = CURRENT_DATE
                                 THEN k.daily_request_count + 1 ELSE 1 END,
      last_request_date   = CURRENT_DATE,
      total_request_count = k.total_request_count + 1
  FROM usage u, presented p
  WHERE k.api_key_hash = p.hash
    AND (k.is_team OR u.used < $2)
    AND (k.last_request_date < CURRENT_DATE OR k.daily_request_count < k.daily_limit)
  RETURNING k.id
)
SELECT
  (SELECT COUNT(*) FROM bumped)::int AS allowed,
  EXISTS (SELECT 1 FROM api_keys k, presented p WHERE k.api_key_hash = p.hash) AS known;

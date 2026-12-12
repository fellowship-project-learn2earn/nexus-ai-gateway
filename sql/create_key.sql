-- $1 = client IP, $2 = max signups per IP per 24h, $3 = hash salt.
-- Generates the key inside Postgres (no JS crypto module needed in n8n),
-- and refuses to mint more than $2 keys per network per day.
-- Always returns exactly one row; api_key is NULL when the limit is hit.
-- Key format: blb_<8 hex prefix>_<64 hex secret> (288 random bits). Only
-- sha256(key) and the display prefix are stored; the key itself is
-- returned once, here, and never written to the table.
WITH h AS (
  SELECT encode(sha256(convert_to($1::text || $3::text, 'UTF8')), 'hex') AS ip
),
k AS MATERIALIZED (
  SELECT 'blb_' || left(replace(gen_random_uuid()::text, '-', ''), 8) || '_' ||
         replace(gen_random_uuid()::text, '-', '') || replace(gen_random_uuid()::text, '-', '') AS key
),
ins AS (
  INSERT INTO api_keys (api_key_hash, key_prefix, signup_ip_hash)
  SELECT encode(sha256(convert_to(k.key, 'UTF8')), 'hex'), left(k.key, 12), h.ip
  FROM h, k
  WHERE (SELECT COUNT(*) FROM api_keys
         WHERE signup_ip_hash = h.ip
           AND created_at > NOW() - INTERVAL '24 hours') < $2::int
  RETURNING id
)
SELECT CASE WHEN EXISTS (SELECT 1 FROM ins) THEN (SELECT key FROM k) END AS api_key;

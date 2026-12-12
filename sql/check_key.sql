-- $1 = presented key. Is it a known key? Read-only: nothing is counted, written or locked, and it costs one
-- lookup on the hash index. For endpoints that need a valid key but are not requests to a provider
-- (GET /v1/models), so listing models never uses up quota. Keys are stored hashed, as in check_key_and_quota.sql.
SELECT EXISTS (
  SELECT 1 FROM api_keys WHERE api_key_hash = encode(sha256(convert_to($1::text, 'UTF8')), 'hex')
) AS known;

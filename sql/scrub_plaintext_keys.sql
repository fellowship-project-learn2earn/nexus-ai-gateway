-- One-off, run ONCE every reader looks keys up by hash: the gateway service 0.2+ and the n8n workflows built
-- from this repository's current sql/ (re-imported). Run it before that and older readers reject every key.
--
-- 1. Removes the plaintext of keys issued before hashing (their hashes were backfilled by schema.sql).
-- 2. Makes the trigger discard plaintext from now on, so an admin INSERT of a plaintext key stores only its hash.
-- Idempotent. Not reversible: the plaintext is gone, which is the point. Back up first if in doubt.
CREATE OR REPLACE FUNCTION api_keys_hash_plaintext() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF NEW.api_key IS NOT NULL THEN
    NEW.api_key_hash := encode(sha256(convert_to(NEW.api_key, 'UTF8')), 'hex');
    NEW.key_prefix   := COALESCE(NEW.key_prefix,
                             left(NEW.api_key, CASE WHEN NEW.api_key LIKE 'blb\_%' THEN 12 ELSE 8 END));
    NEW.api_key      := NULL;
  END IF;
  RETURN NEW;
END $$;

UPDATE api_keys SET api_key = NULL WHERE api_key IS NOT NULL;

SELECT COUNT(*) FILTER (WHERE api_key IS NOT NULL)::int AS plaintext_remaining,
       COUNT(*) FILTER (WHERE api_key_hash IS NULL)::int AS unhashed_rows
FROM api_keys;

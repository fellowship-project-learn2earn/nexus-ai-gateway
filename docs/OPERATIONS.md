# Operations runbook

> Traffic is moving from these n8n workflows to the gateway service in `gateway/`. **[CUTOVER.md](CUTOVER.md) is the
> ordered production runbook**: it sequences the database upgrade, the workflow refresh, the traffic stages and
> the clean-up described here. Until stage B is complete, this page still describes production.

The gateway is three n8n workflows plus one Postgres table. **This repository is the source of truth**: the
workflow JSON in `n8n/` is generated from tested sources (`python3 n8n/build_workflows.py`), so losing an n8n
instance never means losing the workflows.

Self-hosted n8n only. These workflows read secrets with `$env.*`, which n8n Cloud blocks, and the Variables
feature (`$vars`) is Enterprise-only on self-hosted n8n.

## Environment variables (on the n8n service)

| Variable | Purpose |
|---|---|
| `N8N_HOST` | bare hostname only, e.g. `gateway.baalebo.xyz` (no `https://`: a prefix here produces `https://https://...`) |
| `N8N_PROTOCOL` | `https` |
| `N8N_WEBHOOK_URL` | `https://gateway.baalebo.xyz/` (use this, not the deprecated `WEBHOOK_URL`) |
| `N8N_ENCRYPTION_KEY` | generate once, keep it, never change it after credentials exist: saved credentials become unreadable |
| `GATEWAY_API_KEY` | the master key. Bypasses quotas and the database, so it keeps working if Postgres is down. `python3 -c "import secrets; print(secrets.token_hex(32))"` |
| `GROQ_API_KEY`, `CEREBRAS_API_KEY`, `OPENROUTER_API_KEY`, `GOOGLE_API_KEY`, `MISTRAL_API_KEY`, `COHERE_API_KEY`, `GITHUB_TOKEN`, `SAMBANOVA_API_KEY`, `HF_API_KEY` | provider keys; any can be omitted and that provider is skipped |
| `IP_HASH_SALT` | random string; signup IPs are stored only as a salted hash |
| `PUBLIC_DAILY_CAP` | optional, default `5000`: total requests per day across all non-master keys |
| `SIGNUPS_PER_IP_PER_DAY` | optional, default `10` (mobile carriers share IPs, so don't set it too low) |
| `NODE_FUNCTION_ALLOW_BUILTIN` | `crypto`: the master-key check compares keys in constant time with Node's `crypto` module |
| `GATEWAY_DEADLINE_MS` | optional, default `60000`: stop trying new providers after this long |
| `<PREFIX>_MODEL`, `<PREFIX>_URL` | optional overrides per provider, prefixes `GROQ`, `CEREBRAS`, `OPENROUTER`, `MISTRAL`, `COHERE`, `GITHUB`, `SAMBANOVA`, `HF`; plus `GEMINI_MODEL`. A retired model is fixed by changing a variable, not code |

Changing a variable redeploys the service. Use Postgres 17 or newer for new databases.

## First deployment

1. Create the Postgres database and run `sql/schema.sql` against it. It is idempotent and also upgrades the earlier
   version of the table in place.
2. Set the environment variables above and let n8n redeploy.
3. In n8n, create a credential of type **Postgres** for that database (SSL on for Railway).
4. Import `n8n/gateway.workflow.json`, `n8n/signup.workflow.json` and `n8n/health.workflow.json`.
5. Open **Check Key And Quota** (gateway workflow) and **Create Key** (signup workflow) and select the Postgres
   credential. Click *Execute step* once on each to confirm n8n accepts the parameters. They were written for the
   Postgres node v2.5; if your n8n version differs, re-select the named options (query, query parameters) in the UI.
6. **Publish all three workflows.** Each has its own Publish button; an unpublished workflow has no production URL.
7. Verify (below).

## Verify

```bash
GW=https://gateway.baalebo.xyz/webhook

curl -s $GW/baalebos-ai-health                                   # {"status":"ok",...}

KEY=$(curl -s -X POST $GW/baalebos-ai-signup | python3 -c "import sys,json;print(json.load(sys.stdin)['api_key'])")
curl -s -X POST $GW/baalebos-ai -H "Content-Type: application/json" -H "x-api-key: $KEY" \
  -d '{"message":"say hello"}'                                    # 200 with text

curl -s -X POST $GW/baalebos-ai -H "Content-Type: application/json" -H "x-api-key: wrong" \
  -d '{"message":"hi"}'                                           # 401
```

## Routine

**Uptime.** Point an uptime monitor at `/webhook/baalebos-ai-health`. On n8n it checks n8n only, not the database or
providers. Once the gateway serves it (cut-over stage A), also monitor `/health`, which reports `degraded` when no
provider is available.

**Provider health.** Providers retire models without notice. As the master key, ask every provider at once and
read the raw errors:

```bash
curl -s -X POST $GW/baalebos-ai -H "Content-Type: application/json" -H "x-api-key: $GATEWAY_API_KEY" \
  -d '{"message":"Reply with the single word OK","mode":"fanout","debug":true}' | python3 -m json.tool
```

Fix a failing provider by setting its `<PREFIX>_MODEL` variable.

**Backups.** Enable volume backups on the Postgres service in Railway, and keep an off-platform copy:

```bash
pg_dump "postgresql://USER:PASSWORD@HOST:PORT/DBNAME" > backup-$(date +%F).sql
```

**Managing keys** (run in the database console). Keys are stored as `sha256` hashes, so find a row by hashing the
key someone gives you, or by its display prefix (`key_prefix`, such as `blb_1a2b3c4d`), which is safe to show and log:

```sql
-- usage today
SELECT COUNT(*) AS keys, SUM(daily_request_count) FILTER (WHERE last_request_date = CURRENT_DATE) AS requests_today
FROM api_keys;

-- what the public cap sees today (kept by a trigger; equals the public part of the line above)
SELECT COALESCE(SUM(used), 0) AS public_requests_today FROM public_usage WHERE day = CURRENT_DATE;

-- find a key
SELECT id, key_prefix, label, daily_limit, daily_request_count FROM api_keys
WHERE api_key_hash = encode(sha256(convert_to('<key>', 'UTF8')), 'hex');

-- raise one key's daily limit
UPDATE api_keys SET daily_limit = 500 WHERE api_key_hash = encode(sha256(convert_to('<key>', 'UTF8')), 'hex');

-- revoke a key (the SDK registers a fresh one automatically on its next call)
DELETE FROM api_keys WHERE api_key_hash = encode(sha256(convert_to('<key>', 'UTF8')), 'hex');

-- a key that should bypass the shared public cap
UPDATE api_keys SET is_team = TRUE, label = 'partner-x' WHERE api_key_hash = encode(sha256(convert_to('<key>', 'UTF8')), 'hex');

-- issue a key yourself: a trigger stores its hash (and, after the scrub below, only its hash)
INSERT INTO api_keys (api_key, is_team, label)
VALUES ('blb_' || substr(md5(random()::text), 1, 8) || '_' || replace(gen_random_uuid()::text, '-', '')
        || replace(gen_random_uuid()::text, '-', ''), TRUE, 'partner-y')
RETURNING api_key;   -- copy it now: after the scrub this returns NULL, so generate the key client-side instead
```

**Hashed keys: rollout.** [CUTOVER.md](CUTOVER.md) places these steps in the overall rollout (steps 1 to 3 and
6); this section explains each of them. Keys are looked up by `sha256(key)`. New keys (`blb_<8 hex>_<64 hex>`) are stored only as
that hash plus a display prefix, and keys issued earlier keep working because their hashes are backfilled. Every
step below leaves service running:

1. **Back up** the database (see *Backups*).
2. **Run `sql/schema.sql`.** It is idempotent and takes milliseconds:
   - adds `api_key_hash` and `key_prefix`;
   - backfills the hashes;
   - makes the plaintext column optional;
   - adds a trigger that hashes any plaintext key written by older code;
   - adds the `public_usage` counter the global cap reads, with the trigger that keeps it in step with
     `api_keys`. Writers to `api_keys` pause for the few milliseconds the counter takes to build.

   Older code keeps working unchanged after this step.
3. **Re-import the n8n workflows** (`n8n/gateway.workflow.json`, `n8n/signup.workflow.json`) and re-select the
   Postgres credential, as in *First deployment* steps 4 to 6.
4. **Deploy the gateway service** with this release.

   Do steps 3 and 4 in that order and close together. A key minted by an updated component exists only as a hash,
   and a not-yet-updated n8n gateway would reject it.
5. **Verify:**
   - sign up (`curl -X POST .../baalebos-ai-signup`): the key starts with `blb_`;
   - chat with that key, and with an older key;
   - `SELECT COUNT(*) FROM api_keys WHERE api_key_hash IS NULL` returns 0.
6. **Scrub the plaintext of older keys:**

   ```bash
   psql "$DATABASE_URL" -f sql/scrub_plaintext_keys.sql
   ```

   The script prints `plaintext_remaining | 0`. From then on the table holds no usable key. This step cannot be
   undone, and any reader you missed in step 3 now rejects every key, so do it only after step 5.

**The public-usage counter.** `PUBLIC_DAILY_CAP` is checked against `public_usage`, a per-day counter split
into 64 rows, instead of adding up `api_keys` on every request. A trigger on `api_keys` keeps it equal to the
public part of *usage today* above, whatever writes to the table, admin edits included. To check it, compare the
two *usage today* queries. If they ever differ, re-run `sql/schema.sql`: it rebuilds the counter. It grows by at most
64 small rows a day; to prune it, `DELETE FROM public_usage WHERE day < CURRENT_DATE - 30`.

After the rollout, once every reader runs the current statement (both n8n workflows re-imported, or n8n retired),
`DROP INDEX IF EXISTS idx_api_keys_public_usage;`. Nothing reads that index any more, and without it a request's
update of its key needs no index writes.

## Recovery

**Hosting stopped after a Railway trial ended.** Subscribing to a paid plan redeploys the stopped services onto
their existing volumes, but volume data on a trial workspace is deleted 30 days after the trial credits run out.
Check that date first, and keep backups somewhere other than the platform you are backing up.

**Rebuild from scratch.** Follow *First deployment*. Users' saved keys don't need re-issuing: on the first 401 the SDK
registers a new key by itself. Holders of the master key are unaffected.

**Database down.** The master key keeps working. Other callers get a `503`, which the SDK retries. The gateway
starts even while the database is unreachable, and its admin `/health` (master key) reports `"database"` as
`ok`, `unreachable` or `schema_outdated` (run `sql/schema.sql`); it logs the same at start-up.

## Capacity and known limits

- n8n runs in a single process by default. Past modest traffic, move to n8n's queue mode with worker processes.
- `PUBLIC_DAILY_CAP` is a soft circuit breaker: concurrent requests read the counter before any of them commits,
  so they can overshoot it by a few.
- Signup limiting is per network and best-effort. Someone with many IPs can mint many keys; the public cap bounds
  the total damage.
- `api_keys` stores SHA-256 hashes of keys, not the keys. After the scrub (*Hashed keys: rollout*), reading the table
  doesn't let anyone use a key. A plain unsalted hash is enough here because keys are 288-bit random tokens, not
  passwords. Still treat the database as sensitive: it holds signup-IP hashes and usage counters.
- Free-tier provider terms apply to everything routed through the gateway. Say so to your users.

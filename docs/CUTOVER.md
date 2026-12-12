# Production rollout runbook: n8n → gateway service

This is the one ordered runbook for taking everything merged so far into production. It covers:
- the database upgrade (hashed keys and the public-usage counter);
- the n8n workflow refresh;
- moving public traffic on `gateway.baalebo.xyz` from the n8n workflows to the gateway service (`gateway/`), in
  stages that are each undone by deleting one routing rule;
- the clean-up afterwards, and publishing the SDKs.

Do the steps in order. Every step until the scrub (step 6) can be undone, and service stays up throughout.

## The order at a glance

| # | Step | Undo | Wait before the next step |
|---|---|---|---|
| 1 | [Upgrade the database](#step-1-upgrade-the-database): back up, run `sql/schema.sql` | restore the backup | none |
| 2 | [Refresh n8n](#step-2-refresh-n8n): re-import the workflows, apply the compose changes | re-import the previous JSON | none |
| 3 | [Deploy the gateway](#step-3-deploy-the-gateway) next to n8n (no public traffic yet) | `docker compose stop gateway` | none |
| 4 | [Stage 0](#stage-0-staging-hostname-and-client-acceptance): staging hostname and client acceptance | delete the staging hostname | until the exit criteria pass |
| 5 | [Stage A](#stage-a-route-v1-to-the-gateway): route `/v1` and `/health` to the gateway | delete rule A | 24 hours |
| 6 | [Scrub plaintext keys](#step-6-scrub-plaintext-keys) | **none, irreversible** | none |
| 7 | [Stage B](#stage-b-route-the-legacy-api-to-the-gateway): route the legacy API to the gateway | delete rule B | 7 days |
| 8 | [Stage C](#stage-c-retire-the-n8n-request-workflows): retire the n8n request workflows, drop the old index | re-publish the workflows | none |
| 9 | [Publish the SDKs](#step-9-publish-the-sdks) | deprecate the release | none |

Before you start, have:
- a checkout of `main`, shell access to the docker host (or the platform console), and `psql`;
- the database URL n8n's Postgres credential uses;
- access to the Cloudflare Zero Trust dashboard;
- one normal (non-master) API key for the smoke tests (`curl -X POST https://gateway.baalebo.xyz/webhook/baalebos-ai-signup`);
- the smoke tool, installed where you will run checks, with that key in the environment rather than on the
  command line, so it stays out of shell history:

  ```bash
  python3 -m venv ~/.venvs/nexus-smoke && . ~/.venvs/nexus-smoke/bin/activate && pip install ./gateway
  read -rs BAALEBOS_SMOKE_KEY && export BAALEBOS_SMOKE_KEY   # paste the normal (non-master) key
  ```

  It is also in the gateway image: `docker compose exec -e BAALEBOS_SMOKE_KEY gateway nexus-gateway-smoke ...`.
  Each run with a key counts three requests against that key's daily quota (listing models is not counted).

**Why it is safe to stage**
- Both backends serve the same legacy API (`/webhook/baalebos-ai`, `-signup`, `-health`) and use the same `api_keys`
  table, so keys, daily limits and signup limits are shared. A request can land on either backend and behave the
  same.
- The gateway stamps every response with `x-baalebos-gateway: nexus-gateway/<version>`; n8n does not. That header
  shows which backend served a path. `nexus-gateway-smoke` checks it for you.
- SDK and `ai` 1.2+ try `/v1` and fall back to the legacy API where `/v1` is missing, rechecking every 24 hours.
  Routing `/v1` moves those clients over without touching anyone else.

| Stage | `/v1/*`, `/health` | `/webhook/baalebos-ai*` | Who moves | Undo |
|---|---|---|---|---|
| 0. Staging | gateway (staging host only) | gateway (staging host only) | nobody | delete the staging hostname |
| A | **gateway** | n8n | SDK/CLI 1.2+ and OpenAI-compatible clients | delete rule A |
| B | gateway | **gateway** | everyone | delete rule B |
| C | gateway | gateway | n8n request workflows retired | re-publish the workflows, delete rules A and B |

Routing lives in the Cloudflare Tunnel: *Zero Trust → Networks → Tunnels → (your tunnel) → Public Hostname*. The
existing `gateway.baalebo.xyz → http://n8n:5678` entry stays throughout as the catch-all, which keeps the n8n editor
reachable. Cloudflare matches entries top to bottom, so every rule below must sit **above** it.

> If the hostname is served by something other than this tunnel (for example a platform's own domain routing),
> apply the same path rules there. The stages, checks and rollback are unchanged.

## Step 1: upgrade the database

Every component in this release looks keys up by `sha256(key)` and checks the public cap against `public_usage`.
Until `sql/schema.sql` has run, the gateway answers every keyed request with `503` (its log and admin `/health`
say `schema_outdated`). The current n8n workflows keep working before and after this step.

1. **Back up:**

   ```bash
   read -rs DATABASE_URL && export DATABASE_URL        # paste it; keeps it out of shell history
   pg_dump "$DATABASE_URL" > backup-$(date +%F).sql
   ```

2. **Run the schema.** It is idempotent, takes milliseconds, and leaves older code working:

   ```bash
   psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -f sql/schema.sql
   ```

3. **Verify:**

   ```bash
   psql "$DATABASE_URL" -c "SELECT COUNT(*) AS unhashed FROM api_keys WHERE api_key_hash IS NULL"      # 0
   psql "$DATABASE_URL" -c "SELECT COALESCE(SUM(used),0) AS public_today FROM public_usage WHERE day = CURRENT_DATE"
   ```

   Details of what the schema changes: [OPERATIONS.md, *Hashed keys: rollout*](OPERATIONS.md).

## Step 2: refresh n8n

The workflows running in n8n were imported before keys were hashed. A key minted by the gateway exists only as a
hash, and an old workflow would reject it, so refresh n8n before the gateway can issue any keys (step 3 onwards).

1. **Re-import** `n8n/gateway.workflow.json`, `n8n/signup.workflow.json` and `n8n/health.workflow.json`, re-select the
   Postgres credential on **Check Key And Quota** and **Create Key**, and publish all three ([OPERATIONS.md,
   *First deployment* steps 4 to 6](OPERATIONS.md#first-deployment)).
2. **Apply the compose changes** to n8n (`N8N_WEBHOOK_URL`, and the model/URL overrides now passed through). This
   restarts n8n for a few seconds:

   ```bash
   docker compose up -d n8n
   ```

3. **Verify** that n8n still serves everything, with old and new keys:

   ```bash
   nexus-gateway-smoke https://gateway.baalebo.xyz --stage before
   ```

   Sign up once more: the new key starts with `blb_` and chats successfully.

## Step 3: deploy the gateway

1. **Deploy it next to n8n** (the `gateway` service in `docker-compose.yml`). No public traffic reaches it yet:

   ```bash
   docker compose up -d --build gateway
   docker compose ps gateway        # STATUS must show (healthy)
   ```

2. **Give it the same configuration n8n has.** Every item below is required:
   - `DATABASE_URL`: the database n8n's Postgres credential points at. Add `?sslmode=require` for Railway. Without
     it, only the master key works and signup fails.
   - `GATEWAY_API_KEY` and `IP_HASH_SALT`: the same values as n8n, so master-key clients and per-network signup
     limits are unchanged.
   - All nine provider keys.
   - Every `<PREFIX>_MODEL` / `<PREFIX>_URL` override set on n8n (`GROQ_MODEL`, `GEMINI_MODEL`, ...), and
     `GATEWAY_DEADLINE_MS` if set. A retired model fixed on n8n must be fixed here too. With `docker-compose.yml`
     both services read the same `.env` entries, so this holds automatically.

3. **Check the database and the provider table.** On the docker host, check the gateway's view:

   ```bash
   docker compose exec gateway python -c "import json,os,urllib.request as u; \
     r=u.Request('http://127.0.0.1:8080/health', headers={'Authorization': 'Bearer '+os.environ['GATEWAY_API_KEY']}); \
     h=json.load(u.urlopen(r)); print('database:', h['database']); print(json.dumps(h['providers'], indent=1))"
   ```

   - `database` must be `ok`. `schema_outdated` means step 1 was skipped or ran against another database;
     `unreachable` means `DATABASE_URL` or the network is wrong; `not_configured` means `DATABASE_URL` is unset.
     The gateway logs the same at start-up.
   - Each provider's `model` must match what n8n uses. All of them should show as closed (not cooling down).

4. **Baseline: confirm the public hostname still passes** as `before` (nothing routes to the gateway yet):

   ```bash
   nexus-gateway-smoke https://gateway.baalebo.xyz --stage before
   ```

## Stage 0: staging hostname and client acceptance

1. Add a public hostname: subdomain `api-staging`, domain `baalebo.xyz`, service **HTTP** `gateway:8080`.

2. Run the smoke test:

   ```bash
   nexus-gateway-smoke https://api-staging.baalebo.xyz --stage b
   ```

3. Run real clients against it, unmodified:

   ```bash
   # official OpenAI SDK
   python - <<'PY'
   import os
   from openai import OpenAI
   c = OpenAI(base_url="https://api-staging.baalebo.xyz/v1", api_key=os.environ["BAALEBOS_SMOKE_KEY"])
   print(c.chat.completions.create(model="auto", messages=[{"role": "user", "content": "say hi"}]).choices[0].message.content)
   PY

   # the ai CLI (1.2+), streaming over /v1
   BAALEBOS_API_URL=https://api-staging.baalebo.xyz BAALEBOS_API_KEY=$BAALEBOS_SMOKE_KEY BAALEBOS_API_STYLE=v1 \
     ai "explain DNS in two sentences"

   # Aider
   OPENAI_API_BASE=https://api-staging.baalebo.xyz/v1 OPENAI_API_KEY=$BAALEBOS_SMOKE_KEY \
     aider --model openai/auto --no-git --message "write a python function that reverses a string"
   ```

   For Continue, add a model to `config.yaml` with `provider: openai`, `model: auto`,
   `apiBase: https://api-staging.baalebo.xyz/v1` and your key. Then ask it something in the chat panel and run one
   edit with tool use (agent mode).

**Exit criteria:**
- the smoke test passes;
- the OpenAI SDK, `ai`, Aider and Continue all get answers;
- a streamed answer appears progressively;
- a tool-using request in Continue completes.

Keep the staging hostname afterwards: it is the quickest way to test the gateway directly.

## Stage A: route `/v1` to the gateway

1. Add a public hostname:
   - subdomain: none, domain `baalebo.xyz` (that is, `gateway.baalebo.xyz`);
   - **path** `^/(v1/.*|health)$`;
   - service **HTTP** `gateway:8080`.

   Drag it above the `gateway.baalebo.xyz → n8n` entry. n8n has no `/v1` or `/health` routes (its own health
   endpoint is `/healthz`), so no existing traffic changes.

2. Verify:

   ```bash
   nexus-gateway-smoke https://gateway.baalebo.xyz --stage a
   ```

3. **Soak for at least 24 hours**, so 1.2+ clients that cached "no /v1" recheck and move over. Watch:
   - `docker compose logs -f gateway`: provider failures, mid-stream errors, `DATABASE_URL` warnings;
   - `/health` with the master key (step 3, item 3): `database` stays `ok`, no provider stuck cooling down;
   - the daily usage query in [OPERATIONS.md](OPERATIONS.md): requests keep flowing, because both backends count
     into the same table.

**Rollback:** delete the stage A entry. Clients fall back to the legacy API on their next request, and nothing else
needs undoing. Then run `nexus-gateway-smoke https://gateway.baalebo.xyz --stage rollback`.

## Step 6: scrub plaintext keys

Every reader now looks keys up by hash: the refreshed n8n workflows (step 2) and the gateway (step 3). Keys issued
before hashing are still stored in plaintext as well; this removes that copy. It is the only step that cannot be
undone, which is why it waits until both backends have served real traffic with hashed lookups.

```bash
psql "$DATABASE_URL" -v ON_ERROR_STOP=1 -f sql/scrub_plaintext_keys.sql     # prints plaintext_remaining | 0
nexus-gateway-smoke https://gateway.baalebo.xyz --stage a                     # an older key still works
```

If you skip the scrub, nothing breaks; the database simply keeps a usable copy of older keys.

## Stage B: route the legacy API to the gateway

1. Add a public hostname:
   - `gateway.baalebo.xyz`;
   - **path** `^/webhook/baalebos-ai(-signup|-health)?$`;
   - service **HTTP** `gateway:8080`.

   Put it above the n8n entry. Leave the n8n workflows **published**: they receive no traffic now, but are the
   rollback.

2. Verify:

   ```bash
   nexus-gateway-smoke https://gateway.baalebo.xyz --stage b
   ```

3. Your uptime monitor on `/webhook/baalebos-ai-health` now watches the gateway. Point a second monitor at `/health`:
   it reports `"status": "degraded"` when no provider is available, which the legacy health endpoint never does.

**What changes for callers:** behaviour stays compatible. The differences are:
- prompts up to `MAX_INPUT_CHARS` (default 200,000) are accepted, where n8n rejected anything over 8,000 characters;
- some error messages are worded differently, though the codes and shapes are the same;
- `fanout` runs every provider concurrently, as before.

**Soak for at least 7 days.**

**Rollback:** delete the stage B entry, then run `--stage a`. Keys created on the gateway during stage B work on
n8n, because both share the database and the workflows re-imported in step 2 look keys up by hash.

## Stage C: retire the n8n request workflows

After 7 days on stage B without a rollback:

1. In n8n, unpublish (deactivate) the gateway, signup and health workflows. Keep the exported JSON, which this
   repository already holds in `n8n/`.
2. Drop the index only the old quota statement read. The gateway never uses it, and without it each request's
   update of its key needs no index write:

   ```bash
   psql "$DATABASE_URL" -c "DROP INDEX IF EXISTS idx_api_keys_public_usage"
   ```

   Keep the `api_key` column. After the scrub it holds no data, but `sql/schema.sql` and the hashing trigger refer
   to it, and the trigger is what turns an admin's plaintext `INSERT` into a hash.
3. Decide whether n8n stays for other automations. If not, remove the n8n catch-all hostname and the `n8n` service.
4. Open a follow-up PR that removes the request path from the repository and updates the docs to describe the
   gateway alone:
   - `n8n/*.js`, `n8n/*.workflow.json` and `n8n/build_workflows.py`;
   - the Node engine and workflow tests;
   - the n8n parts of `docker-compose.yml`.

   Keep `sql/`, which the gateway uses.

## Step 9: publish the SDKs

Publish once stage A has soaked, so new installs talk `/v1` from their first request.

- **Python (`baalebos-ai` 1.2.0):** create a GitHub release tagged `v1.2.0` from `main`. The *Publish to PyPI*
  workflow builds and uploads it through Trusted Publishing. Skip this if 1.2.0 is already on PyPI.
- **TypeScript (`@baalebos/ai` 1.2.0):** from a clean checkout of `main`:

  ```bash
  cd clients/typescript && npm ci && npm test && npm publish --dry-run
  ```

  Check the file list in the dry run, then publish: `npm publish` (it builds first; `publishConfig` makes the
  scoped package public). npm requires two-factor authentication or a granular token with publish rights.

## Quick reference

| I want to... | Do this |
|---|---|
| see which backend served a URL | `curl -sI <url> \| grep -i x-baalebos-gateway` (absent means n8n) |
| check a stage end to end | `nexus-gateway-smoke https://gateway.baalebo.xyz --stage <before\|a\|b\|rollback>` |
| undo the last stage | delete its Public Hostname entry in the tunnel, then run the smoke test for the previous stage |
| see provider and database health | `/health` with the master key ([step 3](#step-3-deploy-the-gateway), item 3) |

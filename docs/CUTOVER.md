# Cut-over runbook: n8n → gateway service

This moves public traffic on `gateway.baalebo.xyz` from the n8n workflows to the gateway service (`gateway/`). It
runs in stages, and each stage is undone by deleting one routing rule.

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

## Prerequisites

1. **Deploy the gateway next to n8n** (the `gateway` service in `docker-compose.yml`):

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
     `GATEWAY_DEADLINE_MS` if set. A retired model fixed on n8n must be fixed here too.

3. **Compare the provider tables.** On the docker host, check the gateway's view:

   ```bash
   docker compose exec gateway python -c "import json,os,urllib.request as u; \
     r=u.Request('http://127.0.0.1:8080/health', headers={'Authorization': 'Bearer '+os.environ['GATEWAY_API_KEY']}); \
     print(json.dumps(json.load(u.urlopen(r))['providers'], indent=1))"
   ```

   Each provider's `model` must match what n8n uses. All of them should show as closed (not cooling down).

4. **Install the smoke tool where you will run checks.** It is in the image already
   (`docker compose exec gateway nexus-gateway-smoke ...`), or install it with `pip install ./gateway`. Give it a key
   through the environment, not the command line, so the key stays out of shell history:

   ```bash
   read -rs BAALEBOS_SMOKE_KEY && export BAALEBOS_SMOKE_KEY   # paste a normal (non-master) key
   ```

   With a key, each run counts four requests against that key's daily quota. The master key has no quota.

5. **Baseline: confirm the current state** passes as `before`:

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
   - `/health` with the master key (prerequisite 3): providers stuck cooling down, latency;
   - the daily usage query in [OPERATIONS.md](OPERATIONS.md): requests keep flowing, because both backends count
     into the same table.

**Rollback:** delete the stage A entry. Clients fall back to the legacy API on their next request, and nothing else
needs undoing. Then run `nexus-gateway-smoke https://gateway.baalebo.xyz --stage rollback`.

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

**Rollback:** delete the stage B entry, then run `--stage a`. Keys created on the gateway during stage B already
work on n8n, because they share the database.

## Stage C: retire the n8n request workflows

After 7 days on stage B without a rollback:

1. In n8n, unpublish (deactivate) the gateway, signup and health workflows. Keep the exported JSON, which this
   repository already holds in `n8n/`.
2. Decide whether n8n stays for other automations. If not, remove the n8n catch-all hostname and the `n8n` service.
3. Open a follow-up PR that removes the request path from the repository and updates the docs to describe the
   gateway alone:
   - `n8n/*.js`, `n8n/*.workflow.json` and `n8n/build_workflows.py`;
   - the Node engine and workflow tests;
   - the n8n parts of `docker-compose.yml`.

   Keep `sql/`, which the gateway uses.

## Quick reference

| I want to... | Do this |
|---|---|
| see which backend served a URL | `curl -sI <url> \| grep -i x-baalebos-gateway` (absent means n8n) |
| check a stage end to end | `nexus-gateway-smoke https://gateway.baalebo.xyz --stage <before\|a\|b\|rollback>` |
| undo the last stage | delete its Public Hostname entry in the tunnel, then run the smoke test for the previous stage |
| see provider health | `/health` with the master key (prerequisite 3) |

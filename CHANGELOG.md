# Changelog

## Gateway service 0.2.1 - Unreleased

### Fixed
- `GET /v1/models` counted as a request against the key's daily quota, because it checked the key with the quota
  statement. OpenAI clients list models on start-up, so each start used up quota. It now checks the key with a new
  read-only `sql/check_key.sql` (one index lookup, nothing written or locked):
  - a missing or unknown key is still a 401;
  - a database outage is a 503;
  - a key over its daily limit can still list models; only chat is refused.
- `nexus-gateway-smoke` now uses three requests of a key's quota, not four.

### Added
- The gateway starts while its database is down (the connection pool opens lazily), instead of failing to boot. The
  master key keeps working and keyed requests get a `503` until the database is back.
- Admin `/health` (master key) reports `"database"`: `ok`, `unreachable`, `schema_outdated` (the gateway was
  deployed before `sql/schema.sql` was run) or `not_configured`. The same is logged at start-up, so a missed schema
  upgrade is named rather than showing up only as `503`s.

### Deployment
- `docker-compose.yml`:
  - sets `N8N_WEBHOOK_URL`, which replaces `WEBHOOK_URL` (deprecated since n8n 2.35); `WEBHOOK_URL` is kept for
    older images;
  - passes the optional `<PREFIX>_MODEL` / `<PREFIX>_URL` overrides, `MAX_INPUT_CHARS`, and (to n8n as well)
    `GATEWAY_DEADLINE_MS`, so both gateways read the same `.env` values;
  - drops the obsolete top-level `version` key.
- `.env.example` lists the optional overrides.
- `docs/CUTOVER.md` is now the single ordered production runbook: database upgrade, workflow refresh, gateway
  deployment, cut-over stages, plaintext-key scrub, retiring n8n (dropping `idx_api_keys_public_usage`) and
  publishing the SDKs. `docs/API.md` points to the `/v1` API and states the gateway's input limit.

## TypeScript SDK (@baalebos/ai) 1.2.0 - Unreleased

### Fixed (before first publish)
- The ordered-fallback routing mode is `'fallback'`, as in the HTTP API and the Python SDK. The SDK had named it
  `'models'`, which the legacy API treats as an unknown mode (`auto`), so the fallback order was ignored there.

### Added
- Parity with the Python SDK 1.2:
  - **Keys:** no key to set up. One is registered on first use and saved in Node.js to the same
    `credentials.json` the Python SDK uses; it is registered afresh if the gateway stops recognising it.
  - **Protocols:** the OpenAI-compatible `/v1` API, with automatic fallback to the legacy API (`apiStyle`,
    `BAALEBOS_API_STYLE`).
  - **Methods:** `stream()`, `system` and `messages`; `chatRaw()`, `chatJson()` and `status()` / `checkStatus()`.
  - **Routing:** all four routing modes (`auto`, `manual` + `model`, `fallback` + `models`, `fanout`).
  - **Retries:** 502/503/504 and connection failures, never after a timeout; `timeoutMs` and `AbortSignal`
    cancellation.
  - **Errors:** the Python SDK's error types (`BaalebosAuthError`, `BaalebosRateLimitError`, `BaalebosRequestError`,
    `BaalebosUnavailableError`, `BaalebosConnectionError`, `BaalebosStructuredOutputError`), all under
    `BaalebosError`.
- CI runs the SDK's typecheck and tests on Node 18 and 22, and drives it against a live gateway.

### Changed
- The constructor no longer throws when no URL or key is configured. It uses the public gateway and registers a
  key instead. 1.0 code (`chat(prompt, { mode, temperature })`, `.status` on errors) keeps working.

## Quota counters off the hot path - Unreleased

### Changed
- The public daily cap (`PUBLIC_DAILY_CAP`) is checked against a new `public_usage` counter (at most 64 rows a
  day) instead of a `SUM()` over every key used today. A quota check now costs the same with 100 keys or 200,000:
  median 0.3 ms, against 10 ms for the old statement at 200,000 keys. This applies to both the gateway service and
  the n8n workflows, which are regenerated from the same SQL.
- A trigger on `api_keys` keeps the counter equal to the old `SUM()`, so code still running the earlier statement,
  admin edits and deletes keep it right. Run `sql/schema.sql` before deploying; re-running it rebuilds the counter.
- `sql/schema.sql` no longer creates `idx_api_keys_public_usage`. Existing databases keep it until it is dropped
  after the rollout (`docs/OPERATIONS.md`).

## Hashed API keys - Unreleased

### Security
- API keys are stored as SHA-256 hashes. `check_key_and_quota.sql` hashes the presented key and looks it up by
  `api_key_hash` (unique index). This applies to both the gateway service and the n8n workflows, which are
  regenerated from the same SQL.
- New keys look like `blb_<8 hex>_<64 hex>` (288 random bits) and are never written to the table. Only their hash and
  the display prefix are kept.
- Upgrading is non-breaking. `sql/schema.sql` backfills hashes for existing keys and adds a trigger that hashes
  plaintext written by older code, so old keys keep working and old and new code can run side by side.
- `sql/scrub_plaintext_keys.sql` removes the remaining plaintext once every reader is updated. After it, the
  trigger discards plaintext from admin inserts too. The rollout steps are in `docs/OPERATIONS.md`.

## Gateway service 0.2.0 - Unreleased

### Added
- `docs/CUTOVER.md`: a staged plan for moving `gateway.baalebo.xyz` from n8n to the gateway service
  (staging, `/v1` first, then the legacy API, then retiring n8n), with checks and a one-step rollback at every
  stage.
- `nexus-gateway-smoke`: checks a deployment end to end and verifies which backend serves each path for a given stage.
  It covers health, bad-key rejection, signup, legacy chat, `/v1` models, chat and streaming.
- Every response carries `x-baalebos-gateway: nexus-gateway/<version>`, so traffic served by the gateway can be
  told apart from n8n.
- CORS, open by default like n8n's webhooks, configurable with `CORS_ALLOW_ORIGINS`.
- `GATEWAY_DEADLINE_MS`, the n8n variable name, is accepted for the overall deadline.
- Compose: `cloudflared` waits for the gateway's health check.

### Fixed
- A provider stream that ended with neither a finish reason nor `[DONE]` (the provider hung up part-way) was passed
  on as a complete answer. It now ends in an `upstream_stream_error` event, for OpenAI-style providers, Gemini and
  Cohere alike.

## [1.2.0] - Unreleased

### Added
- The SDK and `ai` speak the gateway service's OpenAI-compatible `/v1/chat/completions` API:
  - `system=` and `messages=` (a whole conversation) on `chat`, `chat_raw` and the new `stream`;
  - `stream()` yields the answer in pieces as they arrive (an async iterator on `AsyncBaalebosAI`);
  - `chat_json` sends its instructions as a real system message.
- `api_style=` / `BAALEBOS_API_STYLE` / `ai --api`: `auto` (default), `v1` or `legacy`. `auto` tries `/v1` and,
  where the gateway has no such route (the n8n gateway), uses the legacy API, remembering that for 24 hours in
  `~/.config/baalebos_ai/endpoints.json`. Clients move to `/v1` by themselves after the cut-over.
- `ai` streams answers by default (`--no-stream` to wait), takes `-s/--system`, and keeps a partial answer on
  screen if the stream breaks (exit code 1). Output stays plain text when piped.
- `BAALEBOS_API_URL` may also be a bare origin (`https://gw.example`) or a `/v1` base URL.

### Changed
- `chat_raw()` on `/v1` returns the legacy keys (`text`, `usedModel`, `provider`, `routingSummary`) plus `usage`
  and the raw OpenAI object as `completion`. On the legacy API it is unchanged.
- `mode="fanout"` always uses the legacy API, which both backends serve; `/v1` has no fan-out.

## [1.1.1] - Unreleased

### Changed
- `BaalebosAI` reuses one pooled `requests.Session` and `AsyncBaalebosAI` reuses one `httpx.AsyncClient`
  (one per event loop), instead of opening a new TCP + TLS connection for every request. Both clients gain
  `close()` / `aclose()` and context-manager support; a closed client reopens its pool if used again.
- Gateway provider id `hf-mistral-7b` is now `hf-qwen2.5-7b`, matching the model it has served since 1.1.0.
  The old id is still accepted as a deprecated alias in `model` and `models`.
- Postgres: a partial covering index (`idx_api_keys_public_usage`) serves the global daily-cap aggregate, which
  runs on every non-master request. Re-run `sql/schema.sql` to apply it (idempotent).
- `docker-compose.yml` now passes `SAMBANOVA_API_KEY`, `IP_HASH_SALT`, `PUBLIC_DAILY_CAP`,
  `SIGNUPS_PER_IP_PER_DAY` and `NODE_FUNCTION_ALLOW_BUILTIN=crypto` to n8n.
- Project URLs point at `fellowship-project-learn2earn/nexus-ai-gateway`.

### Security
- Signup rate limiting could be bypassed: a request without `cf-connecting-ip`, `x-real-ip` or
  `x-forwarded-for` was given a random IP bucket on every call. Such requests now share one bucket.
- The master-key check now uses a constant-time comparison (`crypto.timingSafeEqual` over SHA-256 digests) in a
  Code node, instead of n8n's If-node string equality. Requires `NODE_FUNCTION_ALLOW_BUILTIN=crypto`.

### Removed
- Stale duplicate packages `baalebos-ai-package/` and `clients/python/`, and the superseded
  `n8n/multi-llm-gateway-free.json` workflow. `baalebos_ai/` is the only Python package. The removed files remain in
  git history (last present in commit `fe911a6`).

## [1.1.0] - Unreleased

### Added
- **`AsyncBaalebosAI` now actually ships.** The 1.0.x README documented it, but the published wheel was built
  from a copy of the package that didn't contain it, so `from baalebos_ai import AsyncBaalebosAI` raised `ImportError`.
- Zero-setup authentication: the SDK registers its own key on first use. `BAALEBOS_API_URL` and `BAALEBOS_API_KEY`
  are no longer required, and still take priority when set.
- `chat_json()` (sync and async): structured output with lenient JSON extraction and re-asking.
- `chat_raw()`, `check_status()`, `ai --status`, `--raw`, `--model`, `--version`, and piped input
  (`cat error.log | ai "what went wrong?"`).
- New exceptions `BaalebosRateLimitError`, `BaalebosRequestError`, `BaalebosUnavailableError` and
  `BaalebosStructuredOutputError`. The first three subclass `BaalebosAPIError`, so existing `except` clauses keep working.
- Automatic retries with backoff on 502/503/504 and connection failures, and automatic replacement of an
  auto-registered key the gateway no longer recognises.
- Gateway: `fanout` mode (documented before, now implemented), `temperature` support (it was sent but ignored),
  admin-only `debug`, per-provider model/URL overrides by environment variable, an overall cascade deadline,
  a health endpoint.
- Gateway: database-backed API keys with per-key daily limits, a shared public daily cap and per-network signup limits.
- CI (lint, Python 3.9 to 3.12, SQL and gateway-engine tests, build check), HTTP API docs, an operations runbook,
  and a test suite that pins the 1.0.x public API.

### Changed
- Requires Python 3.9 or newer (was 3.8). Packaging moved from `setup.py` to `pyproject.toml`.
- The gateway returns a real `502` when every provider fails (it used to return `200` with `success: false`).
- Provider error text is no longer exposed to callers.
- Gateway provider ids `gemini-1.5-flash` and `cohere-command-r` are now `gemini-flash` and `cohere-command`, because
  their models are configurable. Anyone using `mode: "manual"` with the old ids must update them; the gateway answers
  400 and lists the valid ids.
- A response with none of the known answer fields now raises `BaalebosAPIError` instead of returning `str(data)`.
- `ai` with no prompt prints usage to stderr and exits 2 (it exited 1).
- Read timeouts are no longer retried; connection failures are.

### Security
- Database queries are parameterised; the `x-api-key` header is never interpolated into SQL.
- Signup IPs are stored only as a salted hash.
- The master-key check refuses an empty header, so an unset `GATEWAY_API_KEY` can't open the gateway.
- Successful gateway executions are not stored by the workflows.

## [1.0.1]
- README added to the PyPI project page.

## [1.0.0]
- Initial release: `BaalebosAI` client, `ai` CLI, typed exceptions.

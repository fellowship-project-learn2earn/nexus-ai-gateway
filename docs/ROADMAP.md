# Roadmap

This roadmap turns the gateway from a free-tier proxy into a daily-driver developer CLI and a cost-aware coding agent.
Each item is meant to ship as its own reviewable PR, with an acceptance criterion that CI can check.

Priorities:
- **P0**: security or maintenance debt.
- **P1**: unlocks the developer-tool use case.
- **P2**: agent capabilities.

## Done (1.1.1)

- [x] Removed the duplicate Python packages (`baalebos-ai-package/`, `clients/python/`) and the superseded workflow.
- [x] Signup rate-limit bypass in `n8n/client_ip.js` closed: requests with no proxy headers share one bucket.
- [x] Constant-time master-key comparison (`n8n/master_key.js`).
- [x] The Python SDK reuses one HTTP connection pool (sync and async).
- [x] Partial covering index for the global daily-cap aggregate (since replaced by the `public_usage` counter).
- [x] `hf-mistral-7b` renamed to `hf-qwen2.5-7b`, with a deprecated alias.
- [x] Project URLs standardised.

## Phase 1: gateway foundations

### P1: hashed API keys
- [x] Store `sha256(api_key)` instead of the raw token, and issue keys as `blb_<8-hex prefix>_<secret>`. The prefix is
  for display only; lookups go through the unique hash index.
- [x] Migration: `api_key_hash` is added and backfilled, `check_key_and_quota.sql` looks up by hash, and a trigger
  hashes plaintext written by older code. `sql/scrub_plaintext_keys.sql` removes the remaining plaintext once every
  reader is updated (rollout: [OPERATIONS.md](OPERATIONS.md), *Hashed keys: rollout*).
- [x] **Accept:** `tests/node/sql.test.mjs` proves an old plaintext key still works after the backfill, and that a
  newly minted key is never stored in plaintext.
- [ ] Run the rollout in production, including the scrub.
- [ ] Drop the empty `api_key` column after cut-over stage C, when no older reader can remain.

### P1: hot-path counters out of the table scan
- [x] The public daily cap reads a sharded `public_usage(day, shard, used)` counter (at most 64 rows a day) instead
  of `SUM()`ing `api_keys`. A trigger on `api_keys` keeps it equal to the old `SUM()`, so the n8n workflows still
  running the earlier statement, admin edits and deletes keep it right during the rollout. Chosen over Redis: it
  needs no new service, stays atomic with the per-key check, and n8n and the gateway share it unchanged.
- [x] **Accept:** quota checks cost O(1) per request. The plan reaches `api_keys` only through the hash index
  (`gateway/tests/test_postgres.py`); median latency is 0.3 ms at 100, 20,000 and 200,000 keys, against 10 ms for
  the old `SUM()` at 200,000. 50 concurrent requests on 50 keys are all counted exactly, 50 on one key never
  exceed its limit, and a request never waits on another key's lock.
- [ ] Run `sql/schema.sql` in production (part of the hashed-keys rollout, *OPERATIONS.md*).
- [ ] Once every reader runs the new statement, drop `idx_api_keys_public_usage`, so the per-key update needs no
  index writes (HOT).
- Per-minute (RPM) limits are not implemented yet; when they are, a Redis/Valkey counter is the natural home.

### P1: OpenAI-compatible gateway service (replaces the n8n hot path)
Slice 1 shipped in `gateway/`; see [gateway/README.md](../gateway/README.md).
- [x] `POST /v1/chat/completions`:
  - `messages[]`, SSE `stream`, `tools` / `tool_choice` and `response_format`;
  - failover until the first streamed chunk.
- [x] `GET /v1/models` and `GET /health`.
- [x] All 9 providers:
  - 7 OpenAI-style providers are proxied natively, with real streaming;
  - Gemini and Cohere are translated, with emulated streaming.
- [x] Auth and quotas reuse `sql/check_key_and_quota.sql`, so keys and counters are shared with n8n. The master key
  is compared in constant time.
- [x] A circuit breaker that honours 429 `Retry-After`, plus 5xx/timeout thresholds and EWMA latency, exposed on
  `/health`.
- [x] Accept: the official `openai` SDK works unmodified (`gateway/tests/test_openai_sdk.py`), and contract tests run
  against mocked providers.
- [x] Native streaming for Gemini (`streamGenerateContent`) and Cohere (v2 stream events).
- [x] Tool-call translation for Gemini and Cohere, both ways, streamed included.
- [x] Per-provider context-window budgets: requests that are too large skip small-window providers.
- [x] The `/baalebos-ai` API (chat, signup and health, also under `/webhook/`) served unchanged. SDK 1.x is tested
  against it end to end.
- Switch over: route the public hostname to this service, then retire the n8n request workflows
  ([CUTOVER.md](CUTOVER.md)).
  - [x] Prepared: a staged runbook with rollback, the `nexus-gateway-smoke` stage checks, the
    `x-baalebos-gateway` backend marker, and n8n parity (CORS, `GATEWAY_DEADLINE_MS`).
  - [ ] Stage 0: staging hostname, smoke test, and client acceptance.
  - [ ] Stage A: `/v1` and `/health` served by the gateway.
  - [ ] Stage B: the legacy API served by the gateway.
  - [ ] Stage C: n8n request workflows retired and removed from the repository.
- [x] Move the SDK and CLI to `/v1` (streaming, `messages[]`, system role), with automatic fallback to the legacy
  API where `/v1` is not deployed yet.
- [ ] Accept: Aider or Continue run against it unmodified, verified against a staging deployment (cut-over stage 0).
- [x] `GET /v1/models` checks the key without counting a request (`sql/check_key.sql`), so clients that list
  models on start-up use no quota (gateway 0.2.1).

### P1: health-aware routing
- [x] Circuit breaking on 429 with `Retry-After`, on 401/403, and on repeated 5xx errors or timeouts. EWMA latency
  is tracked. All of this ships in the gateway service above.
- [ ] Shared breaker state across replicas (Redis).
- [ ] Optional latency-aware ordering in `auto` mode.

### P1: TypeScript SDK parity
- [x] Bring `clients/typescript` up to the Python SDK, 1.2 rather than 1.1.x, so it also speaks `/v1` (`@baalebos/ai` 1.2.0):
  - auto-signup, sharing the Python SDK's saved key in Node.js, and re-registration after a 401;
  - retries;
  - `chatRaw`, `chatJson` and `status`;
  - all four routing modes;
  - `/v1` with automatic fallback, `stream()`, and `system`/`messages`.
- [x] A CI job (Node 18 and 22) runs `tsc --noEmit` and the unit tests, and the gateway job drives the SDK against
  a live gateway (`gateway/tests/test_typescript_sdk.py`).
- [ ] Publish `@baalebos/ai` to npm.

## Phase 2: `ai` as an everyday CLI

Delivered in 1.3.0; see [CLI.md](CLI.md).

- **P1, streaming output:**
  - [x] Render tokens as they arrive (1.2.0).
  - [x] When stdout is a TTY, render Markdown and code with `rich` (the optional `cli` extra); when piped, print
    plain text.
- **P1, context injection:**
  - [x] `@path` file references in prompts, with line ranges, globs and directories.
  - [x] `--diff` attaches `git diff --staged` (`--diff=all`, or any range).
  - [x] `--tree` attaches a repository outline.
  - [x] Project conventions are loaded from `AGENTS.md` / `.ai.md`.
- **P1, sessions:**
  - [x] `ai` with no arguments (or `ai chat`) opens a REPL, and `ai -c` continues the last session.
  - [x] History is kept in `~/.local/share/baalebos_ai/history.db` (SQLite).
- **P1, shell assistant:** [x] `ai -x "<task>"` proposes a command, explains it, then asks
  `[Run / Edit / Copy / Quit]`.
- **P2, bring your own key (BYOK):**
  - [x] Profiles in `config.toml` can point at any OpenAI-compatible endpoint, with the key read from an
    environment variable.
  - [x] When the shared gateway returns 429, a profile's `fallback` chain switches to the user's own endpoint.
- **Accept:**
  - [x] `ai "..." | cat` emits no ANSI codes (tested).
  - [ ] A streamed response shows its first token in under 1.5 s with a warm pool. This needs measuring against
    production.

## Phase 3: coding agent

Delivered in 1.3.0; see [AGENT.md](AGENT.md).

- **P2, tool-calling normalisation:**
  - [x] OpenAI-style `tools` / `tool_calls` work across providers: the gateway translates them, and the SDK exposes
    `complete()`.
  - [x] Models without native tool calling fall back to a JSON tool protocol, building on
    `baalebos_ai/structured.py`.
- **P2, agent runtime** (`baalebos_ai/agent/`):
  - [x] A bounded tool-calling loop with `max_steps`, plus token and request budgets.
- **P2, tools:**
  - [x] `read_file` (by line range), `list_dir` / `glob` and `grep`.
  - [x] `edit_file` (exact search and replace).
  - [x] `apply_patch`: unified-diff patches over several files, applied atomically (1.4.0).
  - [x] `run_command` (with a timeout and truncated output).
  - [x] `git_status` and `git_diff`.
  - [x] An MCP client (stdio) configured in `~/.config/baalebos_ai/config.toml`.
- **P2, quota engineering:**
  - [ ] Tiered sub-routing: strong models plan and edit, while fast 8B models summarise and triage.
  - [x] Pin one provider for a whole session, and hand off on a 429 or 5xx.
  - [x] Compact old tool output after 4 turns.
- **P2, permissions:**
  - [x] Reads run automatically.
  - [x] Edits show a diff preview first.
  - [x] `run_command` needs explicit approval or a command allowlist.
  - [x] `--yes` is allowed only inside the ephemeral Docker sandbox.
- **P2, evaluation harness:** [x] `ai eval` (1.4.0): 15 tasks with checks proven against reference solutions,
  measuring pass rate, steps, tokens, tool-call validity and recovery from injected rate limits
  ([EVALS.md](EVALS.md)). [ ] Tasks in other languages, and drawn from real repositories.

## Phase 4: daily driver without the gateway (1.4.0)

- [x] Provider presets (Groq, Cerebras, Gemini, Mistral, OpenRouter, OpenAI, Ollama), `chain` profiles,
  `defaults.profile` / `BAALEBOS_PROFILE`, and `ai setup` to detect and test them.
- [x] Daily commands: `ai commit`, `ai review` (with `--json --fail-on` for CI), `ai explain`, `ai test-fix`.
- [x] Agent reliability: checkpoints and `ai agent --undo`, `--plan`, retries on provider errors, context
  budgeting, progress indicator.
- [ ] Stream the agent's final answer as it is written.
- [ ] Tiered sub-routing (see Phase 3).

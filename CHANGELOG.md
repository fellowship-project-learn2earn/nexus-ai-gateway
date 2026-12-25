# Changelog

## [1.4.0] - Unreleased

Python SDK and `ai` CLI. Additive: every command, flag and setting of 1.3 works as before.

### Added: works without the gateway ([docs/CLI.md](docs/CLI.md#getting-started-ai-setup))
- **Provider presets:** `groq`, `cerebras`, `gemini`, `mistral`, `openrouter`, `openai` and `ollama`, usable as
  `-p NAME` with only the key in the environment, or as `provider = "groq"` in a profile (any field can be
  overridden).
- **`ai setup`:** finds the gateway, provider keys and a local Ollama, tests each with a one-word request
  (`--no-check` skips this), and saves them as a `chain` profile that becomes the default. When nothing is found,
  it lists where to get a free key.
- **Default profile:** `defaults.profile` and `BAALEBOS_PROFILE`; `-p gateway` always means the shared gateway.
- **`chain = [...]` profiles:** try each named profile or provider in turn on a rate limit, outage or connection
  failure.
- **Direct providers retry** connection errors and 502/503/504 twice with backoff (never timeouts or 429s), and
  accept several key variables (Gemini: `GEMINI_API_KEY` or `GOOGLE_API_KEY`).
- `ai models -p PROFILE` lists a provider's models; `ai doctor` reports the active profile and any profile whose
  key is not set.

### Added: daily commands ([docs/CLI.md](docs/CLI.md#daily-commands))
- **`ai commit`:** writes a message from the staged diff in the style of your recent commits, then asks
  commit / edit / regenerate / quit. Also `-a`, `-m HINT`, `--yes`, `--print`. It commits through `git commit -F`,
  so hooks run, and never commits without a terminal unless `--yes`.
- **`ai review`:** reviews uncommitted changes, `--staged`, `--base BRANCH` or a range. Findings are listed by
  severity with `file:line`; `--json` and `--fail-on SEVERITY` serve CI.
- **`ai explain`:** explains a file, a line range, a symbol (its definition is found with git grep) or a piped
  error; `-q` asks a specific question.
- **`ai test-fix`:** runs the detected or given test command; on failure, the agent fixes the code (that command
  allowed), and the command runs again to verify.

### Added: agent reliability ([docs/AGENT.md](docs/AGENT.md#plan-first-undo-afterwards))
- **Checkpoints and `ai agent --undo [ID]`:**
  - in git, a snapshot of the working tree under `refs/baalebos/checkpoints/`, taken through a temporary index;
  - elsewhere, backups of the files the agent edits;
  - undo lists what it will change and asks; running it again redoes.
- **`--plan`:** a read-only first pass that ends in a numbered plan, then "Execute this plan?".
- **`apply_patch` tool:** unified diffs over several files, all or nothing, with one approval; tolerant hunk
  matching.
- **Retries:** the loop retries rate limits, outages and connection errors (`agent.retries`, default 2, honouring
  `Retry-After`). It then stops with reason `provider_error` instead of a traceback. The transcript is saved
  however a run ends.
- **Context budget:** `agent.context_chars` (default 120,000). Old results are cut short and the oldest steps left
  out of what is sent (the saved session stays whole). On a context-length error, the request is retried once
  with half the budget.
- A spinner while the model is working (rich, on a terminal). `ai agent --allow PATTERN` allows commands for one
  run.

### Added: `ai eval` ([docs/EVALS.md](docs/EVALS.md))
- **Tasks:** 15 Python tasks with checks, each proven to fail on the starting files and pass on a reference
  solution.
- **Runs:** in the Docker sandbox by default, with `--allow-host` needed to run on this machine.
- **Metrics:** pass rate, steps, requests, tokens, time, tool-call validity and stop reasons, as a table or `--json`.
- **Options:** `--inject-429 N` for failure injection, `--fail-under` for CI.

### Changed
- The error for an unavailable model service now reads "Unavailable: …" (it was "Gateway unavailable: …", which
  was wrong for direct providers), and suggests `ai doctor` and `-p`.
- Agent sessions gain a `meta` column (checkpoints); existing history databases are upgraded in place.
### Fixed
- `ai models` without `-p` lists the active profile's models (the one `ai setup` saved), not the gateway's;
  `-p gateway` still lists the gateway's.
- The agent's summary and edit results count lines added and removed (`calc.py (+1 -1)`); a one-line fix
  used to read `+0`.
- Running `ai agent --undo` a second time says it redoes the change (`Redo session …`, `Redone (1 file)`),
  and file counts are singular where they should be.
- `ai setup` shortens long error messages at a word boundary, with an ellipsis, instead of mid-word.
- **Groq preset:** the default model is now `qwen/qwen3.8-27b`. Groq retired `llama-3.3-70b-versatile`, so
  `-p groq` failed with "model does not exist". On Groq's free tier, Qwen passed 15 of 15 `ai eval` tasks.
  `openai/gpt-oss-120b` often called tools it wasn't given, which Groq rejects; it passed 3 of 15, then 0 of 15
  once it hit the free tier's 100 requests a day. `ai setup` now checks that a provider still offers the
  preset's model, and if not, uses a listed alternative that it does offer and saves it in the profile.
- `--model` now chooses the model of a provider profile (`-p groq --model openai/gpt-oss-20b`); before, the preset's
  model always won. It applies to the profile you name, not to its fallbacks.
- **Rate limits:** a direct provider's `Retry-After` header and "try again in 7.98s" message are now read; before,
  they were ignored. The agent waits out such limits for up to `agent.rate_limit_wait` seconds (default 120)
  without using up `agent.retries`. On Groq's free tier (8,000 tokens a minute) 11 of 15 eval tasks used to stop
  with a provider error, because two quick retries ended before the minute was up.
- **Rejected tool calls no longer stop the agent.** When a provider refuses the model's tool call before the
  agent sees it (a tool it wasn't given, arguments that aren't JSON: Groq's `tool_use_failed` and "output that
  could not be parsed"), the model is told what was wrong and which tools exist, and asked again. After two
  rejections in a step, the run switches to the JSON tool protocol. `ai eval` counts each rejection as an invalid
  tool call. Other bad requests, such as an unknown model, still stop the run.

## [1.3.0] - Unreleased

Python SDK and `ai` CLI. Additive: `ai "prompt"`, pipes, every flag and every SDK method of 1.2 work as before.

### Added: everyday CLI ([docs/CLI.md](docs/CLI.md))
- **Formatted output:** Markdown and highlighted code on a terminal with the optional `cli` extra
  (`pip install "baalebos-ai[cli]"`, which adds `rich`). Output is plain when piped, with `--plain`, or with
  `NO_COLOR`. Notes and errors go to stderr.
- **Exit codes:** `0` ok, `1` error, `2` usage, `130` interrupted.
- **Context:**
  - `@path`, `@path:10-40`, `@"with spaces"`, `@glob/**/*.py` and `@dir/` attach files;
  - `--diff[=staged|all|RANGE]` attaches a git diff, and `--tree` the repository's file list;
  - `AGENTS.md` / `.ai.md` are sent as project instructions (`--no-project` turns this off);
  - `--show-context` is a dry run.
  - Size caps (60k characters per file, 150k in total) with visible truncation notes; binary files are skipped.
- **Conversations:**
  - saved in SQLite (`~/.local/share/baalebos_ai/history.db`, mode 0600);
  - `ai -c` continues the last one;
  - `ai chat` (or `ai` alone on a terminal) is an interactive session with readline and slash commands: `/new`,
    `/model`, `/system`, `/profile`, `/attach`, `/diff`, `/history`, `/resume`, `/save`, `/clear`, `/exit`;
  - `ai history list|show|export|rm|clear`;
  - `--no-history` / `BAALEBOS_NO_HISTORY` turn saving off.
- **`ai -x "task"`:**
  - proposes a shell command for your OS and shell, with an explanation and a risk rating;
  - then offers `[r]un / [e]dit / [c]opy / [q]uit`;
  - destructive patterns are flagged and need a typed `yes`;
  - it never runs without a terminal;
  - `--print` outputs only the command.
- **`config.toml`:** `~/.config/baalebos_ai/config.toml`, managed with `ai config get|set|unset|list|path|edit`.
  Precedence: flag, then environment, then profile, then `[defaults]`.
- **Profiles (`-p NAME`):**
  - presets of model, system prompt, temperature and endpoint;
  - any OpenAI-compatible endpoint via `base_url` plus `api_key_env` (bring your own key; keys are read from the
    environment, never stored);
  - a `fallback` chain used on 429/503/connection failures, switching before the first streamed piece.
- **Utilities:** `ai models`, `ai doctor` and `ai completion bash|zsh|fish`.

### Added: coding agent ([docs/AGENT.md](docs/AGENT.md))
- **`ai agent "task"`:** a bounded tool-calling loop. Tools:
  - `read_file`, `list_dir`, `glob`, `grep`;
  - `edit_file`, `write_file`;
  - `run_command`;
  - `git_status`, `git_diff`.
- **Paths:** every path is confined to the project root (symlinks and `..` resolved). The agent refuses to run on
  the home directory or `/`.
- **Permissions:**
  - reads run automatically;
  - edits show their diff and ask (`y`/`n`/`always`);
  - commands ask unless they match `agent.allow`;
  - without a terminal, every edit and command is refused.
- **Docker sandbox:** one container per run with `--network none`, `--cap-drop ALL`, `no-new-privileges`, and pids,
  memory and CPU limits. It runs as your uid, sees only the project mounted at `/workspace`, kills commands on
  timeout, and is removed at the end. The image is picked from the project, or set with `--image` /
  `agent.image`. `--network` is opt-in. `--yes` is accepted only with the sandbox.
- **Protocols:** native OpenAI tool calling, with an automatic switch to a JSON tool protocol on
  `400 unsupported_feature`, on a legacy-only gateway, or with `--json-tools`.
- **Routing and budgets:**
  - the first provider is pinned for the run and released on 429/5xx;
  - old tool results are compacted;
  - `max_steps`, `max_requests` and `max_tokens` budgets.
- **Sessions:** transcripts are saved as the run goes, and `ai agent --resume ID` continues one. Ctrl-C asks
  whether to continue and leaves a valid transcript.
- **Closing summary:** steps, requests, tokens, model, files changed, commands run, and actions not approved.
- **MCP:**
  - a stdio Model Context Protocol client, with no SDK dependency;
  - servers configured in `[mcp.servers.NAME]`, managed with `ai mcp add|list|test|remove`;
  - their tools are exposed as `mcp__<server>__<tool>`, asking before each call unless `trust = true`.

### Added: SDK
- `BaalebosAI.complete(messages, tools=, tool_choice=, response_format=, max_tokens=, stop=, top_p=, seed=,
  model=, models=, temperature=)` returns the raw `/v1` completion, `tool_calls` included. It is mirrored on
  `AsyncBaalebosAI`. On a legacy-only gateway it raises `BaalebosConfigError`.
- `list_models()`, sync and async: `GET /v1/models`.
- `BaalebosAPIError.code` carries the `/v1` error code, e.g. `unsupported_feature` or `model_not_found`.

### Dependencies
- `tomli` on Python < 3.11, for reading `config.toml`.
- The optional `cli` extra adds `rich`.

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

## TypeScript SDK (@baalebos/ai) 1.3.0 - Unreleased

### Added
- `client.complete(messages, { tools, tool_choice, response_format, max_tokens, stop, top_p, seed, model, models,
  temperature, signal })` returns the raw `/v1` chat completion, `tool_calls` included, with types `Tool`,
  `ToolCall`, `ToolChoice` and `ChatCompletion`. `Message` accepts the `tool` role, `tool_calls` and
  `tool_call_id`.
- `client.listModels()`: `GET /v1/models`.
- `BaalebosAPIError.code` carries the `/v1` error code (e.g. `'unsupported_feature'`).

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

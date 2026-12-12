# Baalebos AI Gateway (OpenAI-compatible)

This is the gateway service that replaces the n8n request path (moving traffic over: [docs/CUTOVER.md](../docs/CUTOVER.md)). It speaks the OpenAI Chat Completions API in
front of the same nine free-tier providers, so existing OpenAI clients work without an adapter: the OpenAI SDKs,
LangChain, Aider, Continue and `curl`.

It also serves the n8n gateway's own API: `/baalebos-ai`, `-signup` and `-health`, under both `/` and
`/webhook/`. The Python SDK 1.x and the `ai` CLI therefore work against it unchanged, and moving traffic off n8n
is a matter of routing the public hostname to this service.

Both gateways use the same `api_keys` table, so keys, daily limits and signup limits are shared. A key minted by
either one works on both.

## API

| Endpoint | Auth | Notes |
|---|---|---|
| `POST /v1/chat/completions` | key | `messages[]` (system / developer / user / assistant / tool), `stream`, `stream_options.include_usage`, `tools`, `tool_choice`, `response_format`, `temperature`, `top_p`, `max_tokens`, `stop`, `seed` |
| `GET /v1/models` | key (not counted) | `auto`, plus every configured provider with its capabilities and whether it is available right now. The key is checked but no request is counted, so clients that list models on start-up use no quota. |
| `GET /health` | none | Status and provider counts. With the master key it also returns per-provider breaker state and EWMA latency |
| `POST /baalebos-ai` | key | The n8n API, unchanged: `{message, mode, model, models, temperature, debug}` returns `{success, text, output, usedModel, provider, routingSummary, ...}`. Modes are `auto`, `manual`, `fanout` and `fallback`. Also served under `/webhook/` |
| `POST /baalebos-ai-signup` | none | Returns `{api_key}`. Limited to `SIGNUPS_PER_IP_PER_DAY` keys per network per day. Needs `DATABASE_URL` |
| `GET /baalebos-ai-health` | none | `{"status": "ok", "service": "baalebos-ai"}` |

Send the key as `Authorization: Bearer <key>` or as `x-api-key: <key>`.

### Choosing a model
- `"model": "auto"` (the default) tries every configured provider that can serve the request, in pool order, until
  one answers.
- `"model": "<provider id>"` (for example `groq-llama-3.3-70b`) uses only that provider; it never fails over.
- `"model": "auto", "models": [...]` fails over through your own list, in the order you give.
- `hf-mistral-7b` still works as a deprecated alias of `hf-qwen2.5-7b`.

Some requests can't go to every provider, so the gateway routes around the ones that can't serve them:
- **Tools:** requests with `tools` go only to providers that support tool calling. That is every provider except
  SambaNova and Hugging Face.
- **JSON mode:** requests with `response_format` go only to providers that support JSON mode.
- **Context window:** the gateway estimates the prompt size at about 4 characters per token, adds `max_tokens`,
  and skips any provider whose window is too small. With an explicit model, a request that doesn't fit gets 400
  `context_length_exceeded`. The default windows are 8k tokens for Cerebras and GitHub Models (their free-tier
  limits), 16k for SambaNova, 32k for Hugging Face, 128k for Groq, OpenRouter, Mistral and Cohere, and 1M for
  Gemini.

You can override a provider's capabilities with `<PREFIX>_SUPPORTS_TOOLS=1/0`, `<PREFIX>_SUPPORTS_JSON=1/0` and
`<PREFIX>_CONTEXT_TOKENS`.

Gemini and Cohere are translated in both directions:
- messages and history (assistant tool calls, tool results);
- `tools` and `tool_choice`;
- JSON mode;
- usage and finish reasons.

For Gemini, tool parameter schemas lose the JSON Schema keywords it rejects, such as `additionalProperties` and
`$schema`. Cohere can require a tool call but can't name one, so when `tool_choice` names a function, only that
tool is offered.

### Streaming
- Every provider streams natively. The seven OpenAI-style providers are proxied as they are; Gemini
  (`streamGenerateContent`) and Cohere (v2 stream events) are translated chunk by chunk, tool-call deltas included.
- The gateway fails over until the first chunk has been sent. If a provider fails after that, the stream ends with
  an `error` event and then `[DONE]`. The gateway never restarts on another model partway through an answer.
- A provider stream that stops with neither a finish reason nor `[DONE]` counts as a failure too, so a truncated
  answer is never passed on as a complete one.

### Gateway extras
Every response says which provider answered:
- the `x-baalebos-provider` response header;
- an `x_baalebos` field in the body (`provider` and the `routing` path), which OpenAI SDKs ignore.

When the master key sends `"debug": true`, `routing` also includes each provider's error.

Every response, errors and streams included, also carries `x-baalebos-gateway: nexus-gateway/<version>`. n8n sends
no such header, so during the cut-over it shows which backend served a path. CORS is open to every origin by
default, as n8n's webhooks are (`CORS_ALLOW_ORIGINS`).

### Errors
Errors use OpenAI's format, `{"error": {"message", "type", "code", "param"}}`, so the SDKs raise their usual
exceptions.

| Status | When |
|---|---|
| 400 | Invalid request, or a feature the chosen model can't serve |
| 401 | Missing or invalid key |
| 404 | Unknown model |
| 413 | Input over `MAX_INPUT_CHARS`, or body over `MAX_BODY_BYTES` |
| 429 | The key's daily limit, or the public daily cap |
| 502 | Every provider failed |
| 503 | Key service down, model not configured, or every selected provider cooling down (with `Retry-After`) |

## Reliability
The circuit breaker keeps state per process, per provider:
- **429:** the provider is skipped for its `Retry-After`, or for `PROVIDER_COOLDOWN_S` (default 60 s) if it sends
  none.
- **401 / 403:** a bad provider key benches the provider for ten times the cooldown.
- **Timeouts, network errors and 5xx:** after `PROVIDER_FAILURE_THRESHOLD` failures in a row (default 3), the
  provider is skipped for `PROVIDER_FAILURE_COOLDOWN_S` (default 30 s).
- **Other 4xx:** no penalty, because the request didn't suit that provider.

There are also time limits:
- `PROVIDER_TIMEOUT_S` (default 30) applies to each provider call.
- `GATEWAY_DEADLINE_S` (default 60) caps the whole failover cascade.

A request counts once against quota, however many providers it fails over between.

## Configuration

| Variable | Default | |
|---|---|---|
| `GATEWAY_API_KEY` | none | Master key. Compared in constant time and never checked against the database |
| `DATABASE_URL` | none | Postgres holding `api_keys`. When unset, only the master key is accepted |
| `PUBLIC_DAILY_CAP` | `5000` | Same meaning as in the n8n gateway |
| `SIGNUPS_PER_IP_PER_DAY`, `IP_HASH_SALT` | `10`, `baalebos` | Signup limit. Use the same values as n8n so both gateways share signup buckets |
| `GROQ_API_KEY`, `CEREBRAS_API_KEY`, `OPENROUTER_API_KEY`, `GOOGLE_API_KEY`, `MISTRAL_API_KEY`, `COHERE_API_KEY`, `GITHUB_TOKEN`, `SAMBANOVA_API_KEY`, `HF_API_KEY` | none | Providers without a key are skipped |
| `<PREFIX>_MODEL`, `<PREFIX>_URL`, `<PREFIX>_CONTEXT_TOKENS`, `<PREFIX>_SUPPORTS_TOOLS`, `<PREFIX>_SUPPORTS_JSON` | built in | Per-provider overrides. The prefixes are `GROQ`, `CEREBRAS`, `OPENROUTER`, `GEMINI`, `MISTRAL`, `COHERE`, `GITHUB`, `SAMBANOVA` and `HF` |
| `MAX_INPUT_CHARS` | `200000` | Total characters across all messages |
| `MAX_BODY_BYTES` | `2000000` | |
| `PROVIDER_TIMEOUT_S`, `GATEWAY_DEADLINE_S` | `30`, `60` | `GATEWAY_DEADLINE_MS`, n8n's name for the deadline, is accepted when `GATEWAY_DEADLINE_S` is unset |
| `CORS_ALLOW_ORIGINS` | `*` | Comma-separated origins allowed to call from a browser. Empty disables CORS |
| `PROVIDER_COOLDOWN_S`, `PROVIDER_FAILURE_THRESHOLD`, `PROVIDER_FAILURE_COOLDOWN_S` | `60`, `3`, `30` | |
| `HOST`, `PORT`, `LOG_LEVEL` | `0.0.0.0`, `8080`, `info` | |

Signups are rate-limited by client IP, which is read from `cf-connecting-ip`, then `x-real-ip`, then the last
`x-forwarded-for` entry. Those headers can only be trusted behind the Cloudflare Tunnel, so never publish this
service's port directly.

`GITHUB_TOKEN` is also the name CI systems and developer shells use for their own GitHub token. Set it explicitly
for the gateway (the compose file does) and don't let it be inherited by accident: otherwise the gateway would send
that token to GitHub Models.

## Run it

```bash
# From the repository root
docker compose up -d --build gateway
# or, without Docker
pip install ./gateway && GATEWAY_API_KEY=... GROQ_API_KEY=... nexus-gateway
```

Then run `sql/schema.sql` against the database if you haven't already, and route traffic to `http://gateway:8080`
by following [docs/CUTOVER.md](../docs/CUTOVER.md).

Check a deployment end to end, and which backend serves each path, with the smoke test. It is also installed in the
image:

```bash
BAALEBOS_SMOKE_KEY=... nexus-gateway-smoke https://api-staging.example --stage b
```

## Develop

```bash
pip install -e "gateway[dev]"
cd gateway && pytest -q   # the Postgres tests run only when TEST_DATABASE_URL points at a disposable database
```

The tests cover these areas, all without network access:
- Every provider adapter, against scripted fake providers.
- Failover, streaming and the circuit breaker.
- Auth, using a fake quota store.
- The official `openai` SDK running end to end.
- The Python SDK 1.x running against a live server: signup, chat, `chat_json` and status.
- `sql/check_key_and_quota.sql` against a real Postgres, when `TEST_DATABASE_URL` is set.

# Baalebos AI Gateway (OpenAI-compatible)

This is the gateway service that will replace the n8n request path. It speaks the OpenAI Chat Completions API in
front of the same nine free-tier providers, so existing OpenAI clients work without an adapter: the OpenAI SDKs,
LangChain, Aider, Continue and `curl`.

The n8n workflows still serve `/webhook/baalebos-ai` while this service is in preview. Both use the same
`api_keys` table, so a key minted by `/webhook/baalebos-ai-signup` works here, and both gateways count against the
same daily limit.

## API

| Endpoint | Auth | Notes |
|---|---|---|
| `POST /v1/chat/completions` | key | `messages[]` (system / developer / user / assistant / tool), `stream`, `stream_options.include_usage`, `tools`, `tool_choice`, `response_format`, `temperature`, `top_p`, `max_tokens`, `stop`, `seed` |
| `GET /v1/models` | key | `auto`, plus every configured provider with its capabilities and whether it is available right now |
| `GET /health` | none | Status and provider counts. With the master key it also returns per-provider breaker state and EWMA latency |

Send the key as `Authorization: Bearer <key>` or as `x-api-key: <key>`.

### Choosing a model
- `"model": "auto"` (the default) tries every configured provider that can serve the request, in pool order, until
  one answers.
- `"model": "<provider id>"` (for example `groq-llama-3.3-70b`) uses only that provider; it never fails over.
- `"model": "auto", "models": [...]` fails over through your own list, in the order you give.
- `hf-mistral-7b` still works as a deprecated alias of `hf-qwen2.5-7b`.

Requests that use `tools` or JSON mode go only to providers that support them. Today tools are supported on Groq,
Cerebras, OpenRouter, Mistral and GitHub Models. Override a provider's flags with `<PREFIX>_SUPPORTS_TOOLS=1/0` or
`<PREFIX>_SUPPORTS_JSON=1/0`.

### Streaming
- Seven providers speak the OpenAI API natively and are streamed token by token.
- Gemini and Cohere streams are emulated: the whole answer arrives as one chunk.
- The gateway fails over until the first chunk has been sent. If a provider fails after that, the stream ends with
  an `error` event and then `[DONE]`. The gateway never restarts on another model partway through an answer.

### Gateway extras
Every response says which provider answered:
- the `x-baalebos-provider` response header;
- an `x_baalebos` field in the body (`provider` and the `routing` path), which OpenAI SDKs ignore.

When the master key sends `"debug": true`, `routing` also includes each provider's error.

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
| `GROQ_API_KEY`, `CEREBRAS_API_KEY`, `OPENROUTER_API_KEY`, `GOOGLE_API_KEY`, `MISTRAL_API_KEY`, `COHERE_API_KEY`, `GITHUB_TOKEN`, `SAMBANOVA_API_KEY`, `HF_API_KEY` | none | Providers without a key are skipped |
| `<PREFIX>_MODEL`, `<PREFIX>_URL` | built in | Per-provider overrides. The prefixes are `GROQ`, `CEREBRAS`, `OPENROUTER`, `GEMINI`, `MISTRAL`, `COHERE`, `GITHUB`, `SAMBANOVA` and `HF` |
| `MAX_INPUT_CHARS` | `200000` | Total characters across all messages |
| `MAX_BODY_BYTES` | `2000000` | |
| `PROVIDER_TIMEOUT_S`, `GATEWAY_DEADLINE_S` | `30`, `60` | |
| `PROVIDER_COOLDOWN_S`, `PROVIDER_FAILURE_THRESHOLD`, `PROVIDER_FAILURE_COOLDOWN_S` | `60`, `3`, `30` | |
| `HOST`, `PORT`, `LOG_LEVEL` | `0.0.0.0`, `8080`, `info` | |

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

Then point a Cloudflare Tunnel public hostname (for example `api.<domain>`) at `http://gateway:8080`, and run
`sql/schema.sql` against the database if you haven't already.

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
- `sql/check_key_and_quota.sql` against a real Postgres, when `TEST_DATABASE_URL` is set.

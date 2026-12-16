# Baalebos AI

Official Python client and terminal CLI for the **Baalebos AI Gateway**: one endpoint in front of nine free-tier LLM
providers (Groq, Cerebras, OpenRouter, Gemini, Mistral, Cohere, GitHub Models, SambaNova, HuggingFace) with automatic
failover. If a provider is rate-limited, retired or down, the next one answers. You never manage a provider key.

## Install

```bash
pip install baalebos-ai           # SDK and the `ai` command
pip install "baalebos-ai[cli]"    # plus formatted (Markdown) output on a terminal
```

Python 3.9 or newer. The coding agent's sandbox uses Docker when it is installed.

## Use it

**Command line**

```bash
ai "explain what a race condition is in one sentence"   # the answer streams in as it is generated
cat error.log | ai "what went wrong here?"     # piped text is appended to your prompt
ai -s "answer in one line" "what is DNS?"      # -s/--system: instructions sent as a system message
ai "summarise this" --no-stream                # wait for the whole answer
ai --status                                    # is the gateway up?
```

Output is plain text (no colour codes) when piped, so `ai ... | less` or `> file` work as expected. With
`pip install "baalebos-ai[cli]"` it is rendered as Markdown on a terminal.

**An everyday developer tool** ([docs/CLI.md](docs/CLI.md)). It works with the shared gateway, and also without
it: `ai setup` finds your provider keys (Groq, Gemini, Mistral, OpenRouter, Cerebras, OpenAI) and a local Ollama,
and chains them as the default.

```bash
ai setup                                                      # detect, test and save the models you can use
ai commit                                                     # a commit message for the staged diff, then commit
ai review --base main                                         # review a branch: findings by severity, file:line
ai explain Store.trim                                         # explain a file, range, symbol or piped error
ai test-fix                                                   # run the tests; the agent fixes failures, then re-checks
ai "why does @tests/test_api.py:120-160 fail?" < pytest.log   # @file references attach files (and line ranges)
ai --diff "write a commit message for this"                   # attach the staged diff; --tree: the file list
ai -c "and how would I test that?"                            # continue the last conversation
ai chat                                                       # interactive session (or just `ai` on a terminal)
ai -x "find files over 100MB changed this week"               # propose a shell command; run/edit/copy after you confirm
ai -p review --diff "review this"                             # profiles: presets, your own endpoint and key, fallbacks
ai models   |   ai doctor   |   ai history   |   ai config set defaults.model mistral-small
```

**A coding agent** ([docs/AGENT.md](docs/AGENT.md)): it reads and edits your project and runs your tests, asking
before each edit and command, with commands in a locked-down Docker sandbox (no network) when Docker is available.
It can also use tools from MCP servers, plan before acting, and undo a run. `ai eval` measures it on 15 built-in
tasks ([docs/EVALS.md](docs/EVALS.md)).

```bash
ai agent "make the failing test in tests/test_dates.py pass"
ai agent --sandbox --yes "add type hints to utils.py and run mypy"
ai agent --plan "split config.py into a package"     # read-only plan, then "Execute this plan?"
ai agent --undo                                      # put the files back as they were before the last run
ai eval -p groq                                      # pass rate, steps, tokens, tool-call validity
```

**Python (synchronous)**

```python
from baalebos_ai import BaalebosAI

client = BaalebosAI()
print(client.chat("What is the capital of Nigeria?"))

# a system message, a whole conversation, or streaming
client.chat("What is DNS?", system="Answer in one line.")
client.chat(messages=[{"role": "user", "content": "hi"}, {"role": "assistant", "content": "hello"},
                      {"role": "user", "content": "tell me a joke"}])
for piece in client.stream("Write a haiku about failover"):
    print(piece, end="", flush=True)
```

**Python (asynchronous)**: for FastAPI, asyncio scripts and the like. Same methods, same errors:

```python
import asyncio
from baalebos_ai import AsyncBaalebosAI

async def main():
    client = AsyncBaalebosAI()
    print(await client.chat("What is the capital of Nigeria?"))
    async for piece in client.stream("Write a haiku"):
        print(piece, end="", flush=True)

asyncio.run(main())
```

**Structured output**: you want a dict, not prose:

```python
data = client.chat_json(
    system_prompt='You are a code reviewer. Return {"severity": "low|medium|high", "summary": "..."}',
    user_prompt=open("diff.patch").read(),
    required_keys=["severity", "summary"],
)
print(data["severity"])
```

No gateway can guarantee that every fallback provider obeys "return only JSON", so `chat_json` sends your
instructions as a system message, extracts the JSON object leniently (bare, in a code fence, or buried in chatter),
and asks again if it still can't parse it. `AsyncBaalebosAI` has the same method.

**Tool calling**: `complete()` sends a conversation with OpenAI options (`tools`, `tool_choice`,
`response_format`, `max_tokens`, …) and returns the raw completion, `tool_calls` included. It is the building block
for your own agents. `list_models()` lists what the gateway offers.

```python
done = client.complete(messages, tools=[...], tool_choice="auto")
calls = done["choices"][0]["message"].get("tool_calls") or []
```

**TypeScript/JavaScript**: [`clients/typescript`](clients/typescript) has the same features in Node.js 18+ and
browsers: key registration (shared with the Python SDK), streaming, `chatJson`, `complete()` and the same error
types.

**Plain HTTP** (any language): see [docs/API.md](docs/API.md).

## Authentication

There is nothing to set up. On first use the SDK asks the gateway for its own key and saves it in
`~/.config/baalebos_ai/credentials.json` (owner-readable only), so every install has its own identity and its own
daily limit. No shared secret ships in the package.

If the gateway ever stops recognising a key it registered for you (for example after a database rebuild), the SDK
replaces it automatically. A key you supply yourself is never swapped silently.

Already have a key? Set it and it takes priority over everything:

```bash
export BAALEBOS_API_KEY="your-gateway-key"
export BAALEBOS_API_URL="https://gateway.baalebo.xyz/webhook/baalebos-ai"   # only needed for a self-hosted gateway
```

or pass them explicitly: `BaalebosAI(api_url="...", api_key="...")`.

## `chat()` parameters

| Parameter | Default | Description |
|---|---|---|
| `prompt` | (required unless `messages`) | the text to send |
| `mode` | `"auto"` | `auto` tries providers in order; `manual` uses only `model`; `fanout` asks several at once; `fallback` tries `models` in order. Other values (such as `fast`, `smart`) are accepted and behave like `auto` |
| `temperature` | `0.7` | sampling temperature, clamped to 0 to 1. `None` leaves it to the provider |
| `model` | `None` | keyword-only. A provider id, for `mode="manual"` |
| `models` | `None` | keyword-only. A list of provider ids, for `fanout` / `fallback` |
| `system` | `None` | keyword-only. Instructions, sent as a system message |
| `messages` | `None` | keyword-only. A whole conversation (`[{"role": ..., "content": ...}]`) instead of `prompt` |

`chat_raw()` takes the same arguments and returns the gateway's full response (`usedModel`, `provider`,
`routingSummary`, `usage`, ...) instead of just the text; on `/v1` the OpenAI `chat.completion` object is included
as `completion`. `stream()` takes them too and yields the answer in pieces.

### Which gateway API the SDK uses

The SDK prefers the OpenAI-compatible `/v1/chat/completions` API (conversations, system messages, streaming). A
gateway that has no `/v1`, such as the n8n gateway, is detected on the first request and served through the legacy
one-prompt API instead. That result is remembered for a day in `~/.config/baalebos_ai/endpoints.json`, so the
SDK switches to `/v1` by itself once the gateway gains it. Set `BAALEBOS_API_STYLE` (or `api_style=`, or
`ai --api`) to `v1` or `legacy` to skip the detection. On the legacy API a conversation is sent as one prompt,
`stream()` yields the whole answer at once, and `mode="fanout"` always uses the legacy API because `/v1` has no
equivalent.

## Error handling

Everything the SDK raises inherits from `BaalebosError`:

| Exception | Raised when |
|---|---|
| `BaalebosConfigError` | the configured URL is malformed, or `complete()` was called on a gateway with only the legacy API |
| `BaalebosConnectionError` | the request never reached the gateway (DNS, refused, timeout) |
| `BaalebosAPIError` | the gateway answered with an error status (`.status_code`, and `.code` from a `/v1` error such as `unsupported_feature`); the classes below are subclasses |
| `BaalebosAuthError` | 401: the gateway rejected a key you supplied |
| `BaalebosRateLimitError` | 429: a daily limit was reached (yours, or the shared public pool) |
| `BaalebosRequestError` | 400/413/422: empty or oversized message, unknown model |
| `BaalebosUnavailableError` | 404/5xx: the gateway is down, mis-addressed, or every provider failed |
| `BaalebosStructuredOutputError` | `chat_json` could not get a valid JSON object |

```python
from baalebos_ai import BaalebosAI, BaalebosError, BaalebosRateLimitError

client = BaalebosAI()
try:
    print(client.chat("Hello"))
except BaalebosRateLimitError:
    print("Daily limit reached; it resets at 00:00 UTC.")
except BaalebosError as e:
    print(f"Something else went wrong: {e}")
```

Connection failures and 502/503/504 responses are retried automatically with backoff. Read timeouts are not, because
the request may already have been processed and counted.

## Limits and privacy

Read this before building on it.

- **It is a free service with no SLA.** Providers' free tiers change; the gateway can be slow or briefly down.
- **Daily limits.** Auto-registered keys get 50 requests a day, and a shared daily cap protects the free provider
  quotas for everyone. Messages are limited to 8,000 characters.
- **Your prompts go to third-party providers.** Free tiers may log or train on what you send. Don't send secrets,
  credentials or personal data. Messages that look sensitive are flagged in the response.
- The gateway is configured not to store successful requests. Failed requests may be logged for debugging.

## OpenAI-compatible API (preview)

`gateway/` is a new gateway service that speaks the OpenAI API: `POST /v1/chat/completions` (with streaming, tools
and JSON mode) and `GET /v1/models`. Point any OpenAI client at it:

```python
from openai import OpenAI
client = OpenAI(base_url="https://<your-gateway>/v1", api_key="<your Baalebos key>")
client.chat.completions.create(model="auto", messages=[{"role": "user", "content": "hi"}], stream=True)
```

It shares keys and quotas with the n8n gateway, and the Python SDK and `ai` use it automatically where it is
deployed. See [gateway/README.md](gateway/README.md).

## Self-hosting

The gateway is a set of n8n workflows plus a Postgres table. Everything needed to run your own is in
[docs/OPERATIONS.md](docs/OPERATIONS.md). Point the SDK at it with `BAALEBOS_API_URL` (the
webhook URL, or just the origin); the `/v1`, signup and health endpoints are derived from it automatically.

## Development

```bash
pip install -e ".[dev]"
pytest                                       # SDK, CLI, agent, MCP and workflow tests (the Docker sandbox tests run when Docker is up)
cd tests/node && npm install && npm test     # SQL, gateway-engine and code-node tests (real Postgres engine, mocked providers)
```

Planned work is tracked in
[docs/ROADMAP.md](docs/ROADMAP.md). See [CONTRIBUTING.md](CONTRIBUTING.md). Licensed under MIT.

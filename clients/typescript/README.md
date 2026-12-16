# @baalebos/ai

TypeScript/JavaScript client for the **Baalebos AI gateway**. It behaves the same as the Python SDK (1.3):
no key to set up, streaming, structured output, automatic failover between free providers, and the same error
types. It works in Node.js 18+ and in browsers, and needs nothing but the global `fetch`.

## Install

```bash
cd clients/typescript
npm install
npm run build
```

This compiles `src/` into `dist/`, which is what gets imported.

## Quick start

```ts
import { BaalebosAI } from "@baalebos/ai";

const client = new BaalebosAI(); // no key needed: one is registered on first use
console.log(await client.chat("What is the capital of Nigeria?"));

// stream the answer as it is written
for await (const piece of client.stream("Write a haiku about Lagos", { system: "You are terse." })) {
  process.stdout.write(piece);
}
```

## Configuration

Everything is optional.

| Option | Environment variable | Default |
|---|---|---|
| `apiUrl` | `BAALEBOS_API_URL` | `https://gateway.baalebo.xyz/webhook/baalebos-ai` |
| `apiKey` | `BAALEBOS_API_KEY` | a saved key, else one registered on first use |
| `apiStyle` | `BAALEBOS_API_STYLE` | `auto` |
| `timeoutMs` | | `60000` per request; for a stream, the longest wait for the next piece |
| `maxRetries` | | `2` |
| `keyStore`, `endpointCache` | | files in Node.js, memory in browsers (see *Keys*) |
| `fetch` | | the global `fetch` |

`apiUrl` can be the gateway's legacy URL (`…/webhook/baalebos-ai`), its origin, or `…/v1`.

**`apiStyle`** picks the wire protocol:
- **`auto`** tries the OpenAI-compatible `/v1/chat/completions` first. If the gateway has no `/v1` (the n8n
  gateway), it uses the legacy API and remembers that for a day.
- **`v1`** or **`legacy`** forces one protocol.

`client.apiStyle` tells you which protocol is in use.

## Usage

```ts
await client.chat("Explain recursion in one sentence");

// a system message, and a whole conversation
await client.chat("Summarise this diff", { system: "You are a code reviewer." });
await client.chat(undefined, {
  messages: [
    { role: "user", content: "Hi" },
    { role: "assistant", content: "Hello! How can I help?" },
    { role: "user", content: "Tell me a joke" },
  ],
});

// routing modes
await client.chat("hi", { mode: "manual", model: "mistral-small" });       // exactly this model
await client.chat("hi", { mode: "fallback", models: ["groq-llama", "mistral-small"] }); // this fallback order
await client.chatRaw("hi", { mode: "fanout" });                            // every provider answers (legacy API)

// the full answer: text, usedModel, provider, routingSummary, usage; on /v1 also the OpenAI object
const raw = await client.chatRaw("hi");
console.log(raw.usedModel, raw.provider, raw.usage?.total_tokens);

// temperature (default 0.7; null leaves it to the provider), and cancellation
const controller = new AbortController();
await client.chat("hi", { temperature: 0.2, signal: controller.signal });
```

**Structured output**: you want an object, not prose:

```ts
const review = await client.chatJson<{ severity: string; summary: string }>(
  'You are a code reviewer. Return {"severity": "low|medium|high", "summary": "..."}',
  diffText,
  { requiredKeys: ["severity", "summary"] },
);
```

No provider is guaranteed to obey "return only JSON". So `chatJson` puts your instructions in a system message and
pulls the JSON object out of the answer leniently, whether it is bare, in a code fence or surrounded by chatter. If
it still finds no valid object, it asks again (`maxAttempts`, default 2).

**Tool calling (agents)**: `complete()` sends a conversation to `/v1` with OpenAI options (`tools`, `tool_choice`,
`response_format`, `max_tokens`, `stop`, `top_p`, `seed`) and returns the untouched `chat.completion` object:

```ts
import type { Message, Tool } from "@baalebos/ai";

const tools: Tool[] = [{ type: "function", function: {
  name: "get_weather", description: "Current weather for a city",
  parameters: { type: "object", properties: { city: { type: "string" } }, required: ["city"] } } }];
const messages: Message[] = [{ role: "user", content: "Weather in Lagos?" }];

const done = await client.complete(messages, { tools, tool_choice: "auto" });
for (const call of done.choices[0].message.tool_calls ?? []) {
  const args = JSON.parse(call.function.arguments);
  messages.push(done.choices[0].message, { role: "tool", tool_call_id: call.id, content: await weather(args.city) });
}
```

The gateway sends tool requests only to providers that support them. If none of the selected models can, it answers
400 and `complete()` throws a `BaalebosRequestError` whose `code` is `'unsupported_feature'`. `complete()` needs the
`/v1` API: on a gateway that serves only the legacy one it throws `BaalebosConfigError`.

**Models**: `await client.listModels()` lists what the gateway offers (`GET /v1/models`, not counted against your
quota).

**Health** needs no key: `await client.status()`, or `checkStatus(apiUrl)`.

## Keys

There is nothing to set up. On first use the client asks the gateway for its own key and keeps it:
- **In Node.js:** in `~/.config/baalebos_ai/credentials.json` (owner-only), the same file the Python SDK uses. One
  machine has one key, whichever SDK registered it. `BAALEBOS_CONFIG_DIR` moves the folder.
- **In browsers:** in memory, for the page's lifetime. Pass a `keyStore` to keep it longer:

  ```ts
  const client = new BaalebosAI({
    keyStore: {
      load: () => localStorage.getItem("baalebos_key") ?? undefined,
      save: (key) => localStorage.setItem("baalebos_key", key),
      forget: () => localStorage.removeItem("baalebos_key"),
    },
  });
  ```

If the gateway stops recognising a key the client registered (for example after a database rebuild), the client
registers a new one and retries, once, even when several requests hit the 401 together. A key you supply through
`apiKey` or `BAALEBOS_API_KEY` is never replaced; a 401 is then a `BaalebosAuthError`.

## Errors

The same types as the Python SDK, all subclasses of `BaalebosError`:

| Error | When |
|---|---|
| `BaalebosConfigError` | bad configuration: a malformed URL, an unknown `apiStyle`, a prompt and `messages` together |
| `BaalebosAPIError` | the gateway answered with an error status (`.status`, also `.statusCode`; `.code` holds the `/v1` error code, e.g. `unsupported_feature`). The types below are subclasses. |
| ├ `BaalebosAuthError` | 401: the key was rejected, or no key could be registered |
| ├ `BaalebosRateLimitError` | 429: a daily limit was reached (it resets at 00:00 UTC) |
| ├ `BaalebosRequestError` | 400/413/422, or an unknown model: the request itself was wrong |
| ├ `BaalebosUnavailableError` | 404/5xx: the gateway is down or mis-addressed, or every provider failed |
| └ `BaalebosConnectionError` | no answer at all: DNS, refused connection, timeout. `.status` is `0`, as in 1.0. |
| `BaalebosStructuredOutputError` | `chatJson` never got a valid JSON object |

Retries:
- 502, 503, 504 and connection failures are retried, with backoff.
- A timeout is never retried, because the request may already have been counted.
- A stream that breaks part-way throws an error rather than returning a short answer.

```ts
import { BaalebosAI, BaalebosRateLimitError, BaalebosError } from "@baalebos/ai";

try {
  console.log(await new BaalebosAI().chat("Hello"));
} catch (err) {
  if (err instanceof BaalebosRateLimitError) console.error("Daily limit reached; try again after 00:00 UTC.");
  else if (err instanceof BaalebosError) console.error(err.name, err.message);
  else throw err;
}
```

## Upgrading from 1.0

1.0 code keeps working unchanged: `new BaalebosAI({ apiUrl, apiKey })`, `chat(prompt, { mode, temperature })`,
`BaalebosConfigError` and `BaalebosAPIError` with `.status`. What changed:
- The constructor no longer throws when `apiUrl` or `apiKey` is missing. It uses the public gateway and registers
  a key instead.
- Errors are more specific subclasses of `BaalebosAPIError`.
- On a gateway with `/v1`, requests go there.

## Development

```bash
npm run typecheck   # tsc --noEmit
npm test            # build, then the unit tests (node:test, scripted fetch)
```

`gateway/tests/test_typescript_sdk.py` also runs `test/live.test.mjs` against a real gateway server.

```
clients/typescript/
├── src/
│   ├── index.ts       # public exports
│   ├── client.ts      # BaalebosAI, checkStatus
│   ├── errors.ts      # the error types
│   ├── structured.ts  # chatJson's prompt building and JSON extraction
│   ├── storage.ts     # where keys and the endpoint cache are kept
│   └── types.ts       # Message, ChatResponse, RoutingMode, ApiStyle
└── test/
    ├── client.test.mjs  # unit tests
    └── live.test.mjs    # against a live gateway
```

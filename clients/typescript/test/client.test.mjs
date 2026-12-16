// Unit tests for the TypeScript SDK against a scripted fetch. Run with `npm test` (builds dist/ first).
import { test, beforeEach } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import * as sdk from '../dist/index.js';

const {
  BaalebosAI, BaalebosAPIError, BaalebosAuthError, BaalebosConfigError, BaalebosConnectionError,
  BaalebosError, BaalebosRateLimitError, BaalebosRequestError, BaalebosStructuredOutputError,
  BaalebosUnavailableError, MemoryKeyStore, splitUrl, deriveUrl,
} = sdk;

const GW = 'https://gw.test';
const LEGACY = `${GW}/webhook/baalebos-ai`;
const V1 = `${GW}/v1/chat/completions`;
const SIGNUP = `${LEGACY}-signup`;
const enc = new TextEncoder();

let dir;
beforeEach(() => {
  dir = fs.mkdtempSync(path.join(os.tmpdir(), 'baalebos-ts-'));
  process.env.BAALEBOS_CONFIG_DIR = dir;
  delete process.env.BAALEBOS_API_KEY;
  delete process.env.BAALEBOS_API_URL;
  delete process.env.BAALEBOS_API_STYLE;
});

const json = (status, body) => new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } });
const completion = (text, extra = {}) => json(200, {
  id: 'c1', object: 'chat.completion', model: 'groq-llama', choices: [{ index: 0, message: { role: 'assistant', content: text }, finish_reason: 'stop' }],
  usage: { prompt_tokens: 3, completion_tokens: 2, total_tokens: 5 }, x_baalebos: { provider: 'groq', routing: ['groq'] }, ...extra,
});
const legacyAnswer = (text) => json(200, { success: true, text, output: text, usedModel: 'groq-llama', provider: 'groq' });
const chunk = (content) => `data: ${JSON.stringify({ choices: [{ index: 0, delta: { content } }] })}\n\n`;

/** An SSE response from raw byte pieces; records whether the reader cancelled it. Like a real fetch, an abort
 *  of the request's signal errors the body. */
function sse(pieces, state = {}, signal) {
  let i = 0;
  const body = new ReadableStream({
    start(c) {
      signal?.addEventListener('abort', () => c.error(signal.reason ?? new Error('aborted')));
    },
    pull(c) {
      if (i < pieces.length) c.enqueue(typeof pieces[i] === 'string' ? enc.encode(pieces[i++]) : pieces[i++]);
      else c.close();
    },
    cancel() { state.cancelled = true; },
  });
  return new Response(body, { status: 200, headers: { 'content-type': 'text/event-stream' } });
}

const hang = (req) => new Promise((_, reject) => req.signal.addEventListener('abort', () => reject(req.signal.reason ?? new Error('aborted'))));

/** A scripted fetch: handler(req, calls) -> Response. Records every request. */
function mock(handler) {
  const calls = [];
  const fetch = async (url, init = {}) => {
    const req = {
      url: String(url), method: init.method ?? 'GET', headers: init.headers ?? {}, signal: init.signal,
      body: typeof init.body === 'string' ? JSON.parse(init.body) : undefined,
    };
    calls.push(req);
    return handler(req, calls);
  };
  return { fetch, calls, to: (url) => calls.filter((c) => c.url === url) };
}

/** The usual gateway: signup mints keys, /v1 and the legacy API answer. */
function gateway(overrides = {}) {
  let minted = 0;
  return mock((req, calls) => {
    if (overrides[req.url]) return overrides[req.url](req, calls);
    if (req.url === SIGNUP) return json(200, { api_key: `minted-${++minted}` });
    if (req.url === V1) return req.body.stream ? sse([chunk('default '), chunk('answer'), 'data: [DONE]\n\n'], {}, req.signal) : completion('default-answer');
    if (req.url === LEGACY) return legacyAnswer('legacy-answer');
    if (req.url === `${LEGACY}-health`) return json(200, { status: 'ok', service: 'baalebos-ai' });
    return json(404, { message: 'not found' });
  });
}

// ---- configuration ---------------------------------------------------------------------------------------
test('splitUrl and deriveUrl accept every documented URL form', () => {
  assert.deepEqual(splitUrl(LEGACY), [GW, LEGACY]);
  assert.deepEqual(splitUrl(`${LEGACY}/`), [GW, LEGACY]);
  assert.deepEqual(splitUrl(GW), [GW, LEGACY]);
  assert.deepEqual(splitUrl(`${GW}/v1`), [GW, LEGACY]);
  assert.deepEqual(splitUrl(`${GW}/baalebos-ai`), [GW, `${GW}/baalebos-ai`]);
  assert.deepEqual(splitUrl('http://localhost:8080/prefix/webhook/baalebos-ai'),
    ['http://localhost:8080/prefix', 'http://localhost:8080/prefix/webhook/baalebos-ai']);
  assert.equal(deriveUrl(`${LEGACY}/`, 'signup'), SIGNUP);
});

test('bad configuration is a BaalebosConfigError', async () => {
  assert.throws(() => new BaalebosAI({ apiUrl: 'gw.test' }), BaalebosConfigError);
  assert.throws(() => new BaalebosAI({ apiUrl: GW, apiStyle: 'grpc' }), BaalebosConfigError);
  process.env.BAALEBOS_API_STYLE = 'nope';
  assert.throws(() => new BaalebosAI({ apiUrl: GW }), BaalebosConfigError);
  delete process.env.BAALEBOS_API_STYLE;
  const client = new BaalebosAI({ apiUrl: GW, apiKey: 'k', fetch: gateway().fetch });
  await assert.rejects(client.chat(), BaalebosConfigError);
  await assert.rejects(client.chat('hi', { messages: [{ role: 'user', content: 'x' }] }), BaalebosConfigError);
  await assert.rejects(client.chat(undefined, { messages: [] }), BaalebosConfigError);
});

test('defaults: the public gateway, and the environment variables', () => {
  assert.equal(new BaalebosAI({ fetch: gateway().fetch }).apiUrl, sdk.DEFAULT_API_URL);
  process.env.BAALEBOS_API_URL = LEGACY;
  process.env.BAALEBOS_API_STYLE = 'legacy';
  const client = new BaalebosAI({ fetch: gateway().fetch });
  assert.equal(client.apiUrl, LEGACY);
  assert.equal(client.apiStyle, 'legacy');
});

// ---- keys ------------------------------------------------------------------------------------------------
test('no key: one is registered on first use and saved where the Python SDK keeps it', async () => {
  const gw = gateway();
  const client = new BaalebosAI({ apiUrl: LEGACY, fetch: gw.fetch });
  assert.equal(await client.chat('hello'), 'default-answer');
  assert.equal(gw.to(SIGNUP).length, 1);
  assert.equal(gw.to(V1)[0].headers.Authorization, 'Bearer minted-1');
  const file = path.join(dir, 'credentials.json');
  assert.deepEqual(JSON.parse(fs.readFileSync(file, 'utf8')), { api_key: 'minted-1' });
  if (process.platform !== 'win32') assert.equal(fs.statSync(file).mode & 0o777, 0o600);

  const again = new BaalebosAI({ apiUrl: LEGACY, fetch: gw.fetch });
  await again.chat('hello');
  assert.equal(gw.to(SIGNUP).length, 1, 'a second client reuses the saved key');
  assert.equal(await again.getApiKey(), 'minted-1');
});

test('concurrent first requests register only one key', async () => {
  const gw = gateway();
  const client = new BaalebosAI({ apiUrl: LEGACY, fetch: gw.fetch });
  await Promise.all(Array.from({ length: 5 }, () => client.chat('hi')));
  assert.equal(gw.to(SIGNUP).length, 1);
});

test('a registered key the gateway stops recognising is replaced once, then the request retried', async () => {
  fs.writeFileSync(path.join(dir, 'credentials.json'), JSON.stringify({ api_key: 'stale' }));
  const gw = gateway({
    [V1]: (req) => (req.headers.Authorization === 'Bearer stale'
      ? json(401, { error: { message: 'invalid API key', type: 'invalid_request_error', code: 'invalid_api_key' } })
      : completion('fresh')),
  });
  const client = new BaalebosAI({ apiUrl: GW, fetch: gw.fetch });
  const answers = await Promise.all([client.chat('a'), client.chat('b'), client.chat('c')]);
  assert.deepEqual(answers, ['fresh', 'fresh', 'fresh']);
  assert.equal(gw.to(SIGNUP).length, 1, 'concurrent 401s share one re-registration');
  assert.deepEqual(JSON.parse(fs.readFileSync(path.join(dir, 'credentials.json'), 'utf8')), { api_key: 'minted-1' });
});

test('a key you supplied is never swapped: a 401 is a BaalebosAuthError', async () => {
  const gw = gateway({ [V1]: () => json(401, { error: { message: 'invalid API key' } }) });
  const client = new BaalebosAI({ apiUrl: GW, apiKey: 'mine', fetch: gw.fetch });
  const err = await client.chat('hi').catch((e) => e);
  assert.ok(err instanceof BaalebosAuthError && err instanceof BaalebosAPIError && err instanceof BaalebosError);
  assert.equal(err.status, 401);
  assert.equal(err.statusCode, 401);
  assert.equal(gw.to(SIGNUP).length, 0);
});

test('BAALEBOS_API_KEY is used as given', async () => {
  process.env.BAALEBOS_API_KEY = 'from-env';
  const gw = gateway();
  await new BaalebosAI({ apiUrl: GW, fetch: gw.fetch }).chat('hi');
  assert.equal(gw.to(V1)[0].headers.Authorization, 'Bearer from-env');
  assert.equal(gw.to(SIGNUP).length, 0);
});

test('signup refusals are typed', async () => {
  const limited = gateway({ [SIGNUP]: () => json(429, { message: 'too many keys' }) });
  await assert.rejects(new BaalebosAI({ apiUrl: GW, fetch: limited.fetch }).chat('hi'), BaalebosRateLimitError);
  const down = gateway({ [SIGNUP]: () => json(503, {}) });
  await assert.rejects(new BaalebosAI({ apiUrl: GW, fetch: down.fetch }).chat('hi'), BaalebosUnavailableError);
  const empty = gateway({ [SIGNUP]: () => json(200, {}) });
  await assert.rejects(new BaalebosAI({ apiUrl: GW, fetch: empty.fetch }).chat('hi'), BaalebosAuthError);
});

test('a custom KeyStore (e.g. for browsers) is used instead of the file', async () => {
  const store = new MemoryKeyStore();
  const gw = gateway();
  await new BaalebosAI({ apiUrl: GW, fetch: gw.fetch, keyStore: store }).chat('hi');
  assert.equal(store.load(), 'minted-1');
  assert.equal(fs.existsSync(path.join(dir, 'credentials.json')), false);
});

// ---- /v1 and the legacy API -------------------------------------------------------------------------------
test('/v1: routing modes, system and messages map onto the OpenAI request', async () => {
  const gw = gateway();
  const client = new BaalebosAI({ apiUrl: LEGACY, apiKey: 'k', fetch: gw.fetch });
  await client.chat('hi');
  await client.chat('hi', { mode: 'manual', model: 'mistral-small', temperature: null });
  await client.chat('hi', { mode: 'fallback', models: ['a', 'b'], system: 'be brief' });
  const convo = [{ role: 'user', content: 'hi' }, { role: 'assistant', content: 'hello' }, { role: 'user', content: 'again' }];
  await client.chat(undefined, { messages: convo });
  const bodies = gw.to(V1).map((c) => c.body);
  assert.deepEqual(bodies[0], { model: 'auto', messages: [{ role: 'user', content: 'hi' }], temperature: 0.7 });
  assert.deepEqual(bodies[1], { model: 'mistral-small', messages: [{ role: 'user', content: 'hi' }] });
  assert.deepEqual(bodies[2], {
    model: 'auto', models: ['a', 'b'], temperature: 0.7,
    messages: [{ role: 'system', content: 'be brief' }, { role: 'user', content: 'hi' }],
  });
  assert.deepEqual(bodies[3].messages, convo);
  assert.equal(client.apiStyle, 'v1');
});

test('chatRaw on /v1 has the legacy keys plus the OpenAI completion', async () => {
  const client = new BaalebosAI({ apiUrl: GW, apiKey: 'k', fetch: gateway().fetch });
  const raw = await client.chatRaw('hi');
  assert.equal(raw.success, true);
  assert.equal(raw.text, 'default-answer');
  assert.equal(raw.output, 'default-answer');
  assert.equal(raw.usedModel, 'groq-llama');
  assert.equal(raw.provider, 'groq');
  assert.deepEqual(raw.routingSummary, ['groq']);
  assert.equal(raw.usage.total_tokens, 5);
  assert.equal(raw.completion.object, 'chat.completion');
});

test('the legacy API: one prompt, x-api-key, every routing mode', async () => {
  const gw = gateway();
  const client = new BaalebosAI({ apiUrl: LEGACY, apiKey: 'k', apiStyle: 'legacy', fetch: gw.fetch });
  assert.equal(await client.chat('hi', { mode: 'manual', model: 'mistral-small' }), 'legacy-answer');
  await client.chat('hi', { mode: 'fallback', models: ['a', 'b'], temperature: null });
  await client.chat('question', { system: 'instructions' });
  await client.chat(undefined, { messages: [{ role: 'user', content: 'hi' }, { role: 'assistant', content: 'yo' }, { role: 'user', content: 'again' }] });
  const calls = gw.to(LEGACY);
  assert.equal(calls[0].headers['x-api-key'], 'k');
  assert.deepEqual(calls[0].body, { message: 'hi', mode: 'manual', temperature: 0.7, model: 'mistral-small' });
  assert.deepEqual(calls[1].body, { message: 'hi', mode: 'fallback', models: ['a', 'b'] });
  assert.equal(calls[2].body.message, 'instructions\n\nquestion');
  assert.equal(calls[3].body.message, 'User: hi\n\nAssistant: yo\n\nUser: again');
  assert.equal(gw.to(V1).length, 0);
});

test('fanout always goes to the legacy API, which serves it on both backends', async () => {
  const gw = gateway();
  const client = new BaalebosAI({ apiUrl: GW, apiKey: 'k', apiStyle: 'v1', fetch: gw.fetch });
  assert.equal((await client.chatRaw('x', { mode: 'fanout' })).success, true);
  assert.equal(gw.to(V1).length, 0);
  assert.equal(gw.to(LEGACY)[0].body.mode, 'fanout');
});

test('1.0 code keeps working: chat(prompt, {mode, temperature}) with apiUrl and apiKey', async () => {
  const gw = gateway({ [V1]: () => json(404, { message: 'Not Found' }) }); // an n8n gateway
  const client = new BaalebosAI({ apiUrl: LEGACY, apiKey: 'k', fetch: gw.fetch });
  assert.equal(await client.chat('What is the capital of Nigeria?', { mode: 'fast', temperature: 0.7 }), 'legacy-answer');
  assert.deepEqual(gw.to(LEGACY)[0].body, { message: 'What is the capital of Nigeria?', mode: 'fast', temperature: 0.7 });
});

// ---- auto: finding out whether there is a /v1 ---------------------------------------------------------------
test('auto: no /v1 route (n8n) -> the legacy API, remembered for a day in endpoints.json', async () => {
  const gw = gateway({ [V1]: () => json(404, { code: 404, message: 'The requested webhook is not registered.' }) });
  const client = new BaalebosAI({ apiUrl: LEGACY, apiKey: 'k', fetch: gw.fetch });
  assert.equal(await client.chat('hi'), 'legacy-answer');
  assert.equal(client.apiStyle, 'legacy');
  await client.chat('again');
  assert.equal(gw.to(V1).length, 1, 'probed once');
  const cache = JSON.parse(fs.readFileSync(path.join(dir, 'endpoints.json'), 'utf8'));
  assert.equal(cache[GW].style, 'legacy');
  assert.ok(Math.abs(cache[GW].checked - Date.now() / 1000) < 60, 'unix seconds, as the Python SDK writes');

  const later = new BaalebosAI({ apiUrl: GW, apiKey: 'k', fetch: gw.fetch });
  assert.equal(later.apiStyle, 'legacy');
  await later.chat('hi');
  assert.equal(gw.to(V1).length, 1, 'a later client skips the probe');

  cache[GW].checked -= 25 * 3600;
  fs.writeFileSync(path.join(dir, 'endpoints.json'), JSON.stringify(cache));
  assert.equal(new BaalebosAI({ apiUrl: GW, apiKey: 'k', fetch: gw.fetch }).apiStyle, 'auto', 'expires after a day');
});

test('auto: a /v1 404 with an OpenAI error object is a request error, not a missing route', async () => {
  const gw = gateway({ [V1]: () => json(404, { error: { message: "model 'nope' not found", code: 'model_not_found' } }) });
  const client = new BaalebosAI({ apiUrl: GW, apiKey: 'k', fetch: gw.fetch });
  await assert.rejects(client.chat('hi', { model: 'nope' }), (e) => e instanceof BaalebosRequestError && /nope/.test(e.message));
  assert.equal(gw.to(LEGACY).length, 0);
  assert.equal(client.apiStyle, 'v1');
});

test('auto: a bare 5xx from a proxy decides nothing', async () => {
  const gw = gateway({ [V1]: () => new Response('<html>bad gateway</html>', { status: 502 }) });
  const client = new BaalebosAI({ apiUrl: GW, apiKey: 'k', maxRetries: 0, fetch: gw.fetch });
  await assert.rejects(client.chat('hi'), BaalebosUnavailableError);
  assert.equal(client.apiStyle, 'auto');
});

// ---- errors, retries, timeouts ------------------------------------------------------------------------------
test('error statuses map to the same types as the Python SDK', async () => {
  const cases = [
    [429, { error: { message: 'daily request limit reached' } }, BaalebosRateLimitError, /daily request limit/],
    [400, { error: { message: 'messages must not be empty' } }, BaalebosRequestError, /must not be empty/],
    [413, { message: 'too large' }, BaalebosRequestError, /too large/],
    [500, { error: { message: 'every provider failed' } }, BaalebosUnavailableError, /every provider failed/],
    [418, { message: 'teapot' }, BaalebosAPIError, /HTTP 418/],
  ];
  for (const [status, body, type, message] of cases) {
    const client = new BaalebosAI({ apiUrl: GW, apiKey: 'k', apiStyle: 'v1', fetch: gateway({ [V1]: () => json(status, body) }).fetch });
    const err = await client.chat('hi').catch((e) => e);
    assert.ok(err instanceof type, `${status} -> ${type.name}, got ${err}`);
    assert.match(err.message, message);
    assert.equal(err.status, status);
  }
  const legacy = new BaalebosAI({ apiUrl: LEGACY, apiKey: 'k', apiStyle: 'legacy', fetch: gateway({ [LEGACY]: () => json(404, {}) }).fetch });
  await assert.rejects(legacy.chat('hi'), (e) => e instanceof BaalebosUnavailableError && /BAALEBOS_API_URL/.test(e.message));
  const noText = new BaalebosAI({ apiUrl: GW, apiKey: 'k', apiStyle: 'legacy', fetch: gateway({ [LEGACY]: () => json(200, { success: true }) }).fetch });
  await assert.rejects(noText.chat('hi'), /returned no text/);
  const html = new BaalebosAI({ apiUrl: GW, apiKey: 'k', apiStyle: 'legacy', fetch: gateway({ [LEGACY]: () => new Response('<html>', { status: 200 }) }).fetch });
  await assert.rejects(html.chat('hi'), (e) => e instanceof BaalebosUnavailableError && /non-JSON/.test(e.message));
});

test('502/503/504 are retried, then reported', async () => {
  let n = 0;
  const flaky = gateway({ [V1]: () => (++n < 2 ? json(503, { error: { message: 'busy' } }) : completion('ok')) });
  assert.equal(await new BaalebosAI({ apiUrl: GW, apiKey: 'k', maxRetries: 1, fetch: flaky.fetch }).chat('hi'), 'ok');
  assert.equal(flaky.to(V1).length, 2);
  const down = gateway({ [V1]: () => json(503, { error: { message: 'busy' } }) });
  await assert.rejects(new BaalebosAI({ apiUrl: GW, apiKey: 'k', maxRetries: 1, fetch: down.fetch }).chat('hi'), BaalebosUnavailableError);
  assert.equal(down.to(V1).length, 2);
});

test('connection failures are retried; if they persist, a BaalebosConnectionError (status 0, as in 1.0)', async () => {
  let n = 0;
  const refused = () => Promise.reject(Object.assign(new TypeError('fetch failed'), { cause: { code: 'ECONNREFUSED' } }));
  const flaky = gateway({ [V1]: () => (++n < 2 ? refused() : completion('ok')) });
  assert.equal(await new BaalebosAI({ apiUrl: GW, apiKey: 'k', maxRetries: 1, fetch: flaky.fetch }).chat('hi'), 'ok');
  const dead = gateway({ [V1]: refused });
  const err = await new BaalebosAI({ apiUrl: GW, apiKey: 'k', maxRetries: 1, fetch: dead.fetch }).chat('hi').catch((e) => e);
  assert.ok(err instanceof BaalebosConnectionError && err instanceof BaalebosAPIError);
  assert.equal(err.status, 0);
  assert.match(err.message, /could not connect/);
  assert.equal(dead.to(V1).length, 2);
});

test('a timeout is reported and never retried (the request may already have counted)', async () => {
  const gw = gateway({ [V1]: hang });
  const client = new BaalebosAI({ apiUrl: GW, apiKey: 'k', timeoutMs: 50, maxRetries: 2, fetch: gw.fetch });
  await assert.rejects(client.chat('hi'), (e) => e instanceof BaalebosConnectionError && /timed out after 0.05s/.test(e.message));
  assert.equal(gw.to(V1).length, 1);
});

test("the caller's AbortSignal cancels the request and is passed through", async () => {
  const gw = gateway({ [V1]: hang });
  const client = new BaalebosAI({ apiUrl: GW, apiKey: 'k', fetch: gw.fetch });
  const controller = new AbortController();
  const pending = client.chat('hi', { signal: controller.signal });
  setTimeout(() => controller.abort(new Error('user cancelled')), 10);
  await assert.rejects(pending, /user cancelled/);
  assert.equal(gw.to(V1).length, 1);
});

// ---- streaming ---------------------------------------------------------------------------------------------
test('stream yields pieces as they arrive, across chunk and UTF-8 boundaries', async () => {
  const text = chunk('héllo ') + chunk('wörld') + 'data: [DONE]\n\n';
  const bytes = enc.encode(': keep-alive\n\n' + text);
  const split = [bytes.slice(0, 20), bytes.slice(20, 41), bytes.slice(41, 42), bytes.slice(42)]; // splits 'é'
  const gw = gateway({ [V1]: () => sse(split) });
  const client = new BaalebosAI({ apiUrl: GW, apiKey: 'k', fetch: gw.fetch });
  const pieces = [];
  for await (const piece of client.stream('hi', { system: 'be brief' })) pieces.push(piece);
  assert.deepEqual(pieces, ['héllo ', 'wörld']);
  assert.equal(gw.to(V1)[0].body.stream, true);
  assert.deepEqual(gw.to(V1)[0].body.messages[0], { role: 'system', content: 'be brief' });
});

test('a stream that fails or stops part-way is an error, never a short answer', async () => {
  const failing = gateway({ [V1]: () => sse([chunk('partial'), `data: ${JSON.stringify({ error: { message: 'provider hung up' } })}\n\n`]) });
  const got = [];
  const err = await (async () => {
    for await (const p of new BaalebosAI({ apiUrl: GW, apiKey: 'k', fetch: failing.fetch }).stream('hi')) got.push(p);
  })().catch((e) => e);
  assert.deepEqual(got, ['partial']);
  assert.ok(err instanceof BaalebosUnavailableError && /provider hung up/.test(err.message));

  const cut = gateway({ [V1]: () => sse([chunk('partial')]) });
  await assert.rejects((async () => {
    for await (const _ of new BaalebosAI({ apiUrl: GW, apiKey: 'k', fetch: cut.fetch }).stream('hi')) { /* drain */ }
  })(), (e) => e instanceof BaalebosConnectionError && /ended before the answer was complete/.test(e.message));
});

test('stopping a stream early releases the connection', async () => {
  const state = {};
  const gw = gateway({ [V1]: () => sse([chunk('a'), chunk('b'), chunk('c'), 'data: [DONE]\n\n'], state) });
  for await (const piece of new BaalebosAI({ apiUrl: GW, apiKey: 'k', fetch: gw.fetch }).stream('hi')) {
    assert.equal(piece, 'a');
    break;
  }
  assert.equal(state.cancelled, true);
});

test('a stream waits as long as the caller takes between pieces; only the gateway is timed', async () => {
  const gw = gateway({ [V1]: (req) => sse([chunk('a'), chunk('b'), 'data: [DONE]\n\n'], {}, req.signal) });
  const pieces = [];
  for await (const piece of new BaalebosAI({ apiUrl: GW, apiKey: 'k', timeoutMs: 30, fetch: gw.fetch }).stream('hi')) {
    pieces.push(piece);
    await new Promise((r) => setTimeout(r, 60)); // slower than the timeout
  }
  assert.deepEqual(pieces, ['a', 'b']);
});

test('a gateway that stalls mid-stream times out', async () => {
  const gw = gateway({
    [V1]: (req) => new Response(new ReadableStream({
      start(c) {
        c.enqueue(enc.encode(chunk('first')));
        req.signal.addEventListener('abort', () => c.error(req.signal.reason ?? new Error('aborted')));
      }, // then nothing more
    }), { status: 200 }),
  });
  const pieces = [];
  const err = await (async () => {
    for await (const p of new BaalebosAI({ apiUrl: GW, apiKey: 'k', timeoutMs: 50, fetch: gw.fetch }).stream('hi')) pieces.push(p);
  })().catch((e) => e);
  assert.deepEqual(pieces, ['first']);
  assert.ok(err instanceof BaalebosConnectionError && /timed out/.test(err.message), String(err));
});

test('stream on the legacy API (or with fanout) yields the whole answer as one piece', async () => {
  const gw = gateway();
  const pieces = [];
  for await (const p of new BaalebosAI({ apiUrl: LEGACY, apiKey: 'k', apiStyle: 'legacy', fetch: gw.fetch }).stream('hi')) pieces.push(p);
  assert.deepEqual(pieces, ['legacy-answer']);
});

// ---- chatJson and status --------------------------------------------------------------------------------------
test('chatJson: a system message on /v1, lenient parsing, and a second attempt', async () => {
  let n = 0;
  const gw = gateway({ [V1]: () => completion(++n === 1 ? 'Sorry, no JSON here.' : 'Sure!\n```json\n{"severity": "low", "note": "a {brace}"}\n```') });
  const client = new BaalebosAI({ apiUrl: GW, apiKey: 'k', fetch: gw.fetch });
  assert.deepEqual(await client.chatJson('triage', 'disk 80% full', { requiredKeys: ['severity'] }), { severity: 'low', note: 'a {brace}' });
  const first = gw.to(V1)[0].body;
  assert.equal(first.messages[0].role, 'system');
  assert.match(first.messages[0].content, /^triage\n\nRespond with ONLY the JSON object/);
  assert.equal(first.temperature, 0.2);

  const never = gateway({ [V1]: () => completion('{"other": 1}') });
  await assert.rejects(
    new BaalebosAI({ apiUrl: GW, apiKey: 'k', fetch: never.fetch }).chatJson('s', 'u', { requiredKeys: ['severity'], maxAttempts: 3 }),
    (e) => e instanceof BaalebosStructuredOutputError && /missing required fields/.test(e.message),
  );
  assert.equal(never.to(V1).length, 3);
});

test('chatJson on the legacy API folds the instructions into the prompt', async () => {
  const gw = gateway({ [LEGACY]: () => legacyAnswer('{"ok": true}') });
  const client = new BaalebosAI({ apiUrl: GW, apiKey: 'k', apiStyle: 'legacy', fetch: gw.fetch });
  assert.deepEqual(await client.chatJson('rules', 'input'), { ok: true });
  assert.match(gw.to(LEGACY)[0].body.message, /^rules\n\ninput\n\nRespond with ONLY/);
});

test('status needs no key and reports an unhealthy gateway', async () => {
  const gw = gateway();
  const client = new BaalebosAI({ apiUrl: `${GW}/v1`, fetch: gw.fetch });
  assert.deepEqual(await client.status(), { status: 'ok', service: 'baalebos-ai' });
  assert.equal(gw.to(SIGNUP).length, 0);
  const sick = gateway({ [`${LEGACY}-health`]: () => json(503, {}) });
  await assert.rejects(sdk.checkStatus(GW, { fetch: sick.fetch }), BaalebosUnavailableError);
});

test('extractJson handles fences, chatter and unrelated braces', () => {
  assert.deepEqual(sdk.extractJson('```json\n{"a": 1}\n```'), { a: 1 });
  assert.deepEqual(sdk.extractJson('see {not json} then {"b": "}"}'), { b: '}' });
  assert.throws(() => sdk.extractJson('[1, 2]'), BaalebosStructuredOutputError);
  assert.throws(() => sdk.extractJson('  '), BaalebosStructuredOutputError);
});

// ---- complete() and listModels(): the raw completion for agents ---------------------------------------
const TOOLS = [{ type: 'function', function: { name: 'read_file', parameters: { type: 'object', properties: {} } } }];
const toolCall = () => json(200, {
  id: 'c2', object: 'chat.completion', model: 'groq-llama',
  choices: [{ index: 0, finish_reason: 'tool_calls', message: { role: 'assistant', content: null, tool_calls: [
    { id: 't1', type: 'function', function: { name: 'read_file', arguments: '{"path":"a.py"}' } }] } }],
});

test('complete passes tools through and returns the untouched completion', async () => {
  const gw = gateway({ [V1]: () => toolCall() });
  const client = new BaalebosAI({ apiUrl: GW, apiKey: 'k', fetch: gw.fetch });
  const messages = [{ role: 'user', content: 'read a.py' }];
  const done = await client.complete(messages, { tools: TOOLS, tool_choice: 'auto', max_tokens: 50 });
  assert.equal(done.choices[0].message.tool_calls[0].function.name, 'read_file');
  assert.deepEqual(gw.calls[0].body, { model: 'auto', messages, tools: TOOLS, tool_choice: 'auto', max_tokens: 50 });
  assert.equal(gw.calls[0].headers.Authorization, 'Bearer k');
});

test('complete validates its input and needs /v1', async () => {
  const client = new BaalebosAI({ apiUrl: GW, apiKey: 'k', fetch: gateway().fetch });
  await assert.rejects(client.complete([]), BaalebosConfigError);
  await assert.rejects(client.complete([{ role: 'user', content: 'x' }], { frequency: 1 }), /frequency/);
  const legacy = new BaalebosAI({ apiUrl: GW, apiKey: 'k', apiStyle: 'legacy', fetch: gateway().fetch });
  await assert.rejects(legacy.complete([{ role: 'user', content: 'x' }]), /\/v1/);
  const n8n = gateway({ [V1]: () => json(404, { code: 404, message: 'webhook not registered' }) });
  const auto = new BaalebosAI({ apiUrl: GW, apiKey: 'k', fetch: n8n.fetch });
  await assert.rejects(auto.complete([{ role: 'user', content: 'x' }]), BaalebosConfigError);
});

test('errors carry the /v1 error code', async () => {
  const gw = gateway({ [V1]: () => json(400, { error: { message: 'no tools here', code: 'unsupported_feature' } }) });
  const client = new BaalebosAI({ apiUrl: GW, apiKey: 'k', fetch: gw.fetch });
  await assert.rejects(client.complete([{ role: 'user', content: 'x' }], { tools: TOOLS }), (err) => {
    assert.ok(err instanceof BaalebosRequestError);
    assert.equal(err.code, 'unsupported_feature');
    assert.equal(err.status, 400);
    return true;
  });
});

test('listModels reads GET /v1/models with the key', async () => {
  const gw = gateway({ [`${GW}/v1/models`]: () => json(200, { object: 'list', data: [{ id: 'auto' }, { id: 'groq-llama' }] }) });
  const client = new BaalebosAI({ apiUrl: GW, apiKey: 'k', fetch: gw.fetch });
  assert.deepEqual((await client.listModels()).map((m) => m.id), ['auto', 'groq-llama']);
  assert.equal(gw.calls[0].method, 'GET');
  assert.equal(gw.calls[0].headers.Authorization, 'Bearer k');
  const down = new BaalebosAI({ apiUrl: GW, apiKey: 'k', fetch: gateway({ [`${GW}/v1/models`]: () => json(503, {}) }).fetch });
  await assert.rejects(down.listModels(), BaalebosUnavailableError);
});

// The SDK against a real gateway service (with scripted providers). gateway/tests/test_typescript_sdk.py starts
// the server and runs this file with BAALEBOS_LIVE_URL set; on its own it is skipped.
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { BaalebosAI, BaalebosRequestError } from '../dist/index.js';

const base = process.env.BAALEBOS_LIVE_URL;
const skip = !base && 'BAALEBOS_LIVE_URL not set';

test('auto mode finds /v1 on the gateway and speaks it, registering a key on first use', { skip }, async () => {
  const client = new BaalebosAI({ apiUrl: `${base}/webhook/baalebos-ai` });
  assert.equal(await client.chat('hello', { system: 'be brief' }), 'default-answer');
  assert.equal(client.apiStyle, 'v1');

  let streamed = '';
  for await (const piece of client.stream('hello')) streamed += piece;
  assert.equal(streamed, 'default answer'); // real SSE through the gateway

  const raw = await client.chatRaw('hi', { mode: 'manual', model: 'mistral-small' });
  assert.equal(raw.usedModel, 'mistral-small');
  assert.ok(raw.provider && raw.routingSummary);
  assert.equal(raw.completion.object, 'chat.completion');

  const convo = [{ role: 'user', content: 'hi' }, { role: 'assistant', content: 'hello' }, { role: 'user', content: 'again' }];
  assert.equal(await client.chat(undefined, { messages: convo }), 'default-answer');
  assert.equal((await client.chatRaw('x', { mode: 'fanout' })).success, true); // through the legacy API
  await assert.rejects(client.chat('hi', { model: 'no-such-model' }), (e) => e instanceof BaalebosRequestError && /no-such-model/.test(e.message));
  assert.deepEqual(await client.status(), { status: 'ok', service: 'baalebos-ai' });
});

test('the legacy API on the same gateway, with the saved key', { skip }, async () => {
  const client = new BaalebosAI({ apiUrl: base, apiStyle: 'legacy' });
  assert.equal(await client.chat('hello'), 'default-answer');
  const raw = await client.chatRaw('hi', { mode: 'manual', model: 'mistral-small' });
  assert.equal(raw.usedModel, 'mistral-small');
  assert.equal(raw.success, true);
  let streamed = '';
  for await (const piece of client.stream('hello')) streamed += piece;
  assert.equal(streamed, 'default-answer'); // the legacy API answers in one piece
});

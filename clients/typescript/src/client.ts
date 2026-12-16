/**
 * TypeScript SDK for the Baalebos AI gateway, with the same behaviour as the Python SDK (1.3):
 *
 * - no key needed: one is registered on first use and saved (shared with the Python SDK in Node.js), and
 *   registered afresh if the gateway stops recognising it;
 * - two wire protocols: the OpenAI-compatible /v1/chat/completions (messages, a system role, streaming) and
 *   the legacy one-prompt API. `apiStyle: 'auto'` (the default) tries /v1 and falls back to the legacy API
 *   when the gateway has none, remembering that for a day;
 * - retries on 502/503/504 and on connection failures, never after a timeout (the request may have counted);
 * - typed errors (./errors).
 *
 * Works in Node.js 18+ and browsers: it needs only the global fetch.
 */
import {
  BaalebosAPIError,
  BaalebosAuthError,
  BaalebosConfigError,
  BaalebosConnectionError,
  BaalebosRateLimitError,
  BaalebosRequestError,
  BaalebosStructuredOutputError,
  BaalebosUnavailableError,
  describeNetworkError,
} from './errors';
import { defaultEndpointCache, defaultKeyStore, readEnv } from './storage';
import type { EndpointCache, KeyStore } from './storage';
import { buildStructuredMessages, buildStructuredPrompt, parseStructuredResponse } from './structured';
import type { ApiStyle, ChatCompletion, ChatResponse, Message, ModelInfo, RoutingMode, Tool, ToolChoice } from './types';

export const DEFAULT_API_URL = 'https://gateway.baalebo.xyz/webhook/baalebos-ai';
export const LEGACY_PATH = '/webhook/baalebos-ai';
const API_STYLES: readonly ApiStyle[] = ['auto', 'v1', 'legacy'];
const RETRY_STATUSES = [502, 503, 504];

export interface BaalebosOptions {
  /** The gateway: its legacy URL (…/webhook/baalebos-ai), its origin, or …/v1. Default: $BAALEBOS_API_URL,
   *  then the public gateway. */
  apiUrl?: string;
  /** Default: $BAALEBOS_API_KEY, then a saved key, then one registered on first use. */
  apiKey?: string;
  /** Default: $BAALEBOS_API_STYLE, then 'auto'. */
  apiStyle?: ApiStyle;
  /** Per request; for a stream, the longest wait for the next piece. Default 60000. */
  timeoutMs?: number;
  /** Extra attempts after a 502/503/504 or a connection failure. Default 2. */
  maxRetries?: number;
  /** Where an auto-registered key is kept. Default: credentials.json (Node.js) or memory (browsers). */
  keyStore?: KeyStore;
  /** Where "this gateway has no /v1" is remembered. Default: endpoints.json (Node.js) or memory (browsers). */
  endpointCache?: EndpointCache;
  /** A fetch implementation. Default: the global fetch. */
  fetch?: typeof fetch;
}

export interface ChatOptions {
  /** Default 'auto'. */
  mode?: RoutingMode;
  /** Default 0.7. null sends none, leaving it to the provider. */
  temperature?: number | null;
  /** With mode 'manual' (or on /v1 with any mode): the one model to use. */
  model?: string;
  /** With mode 'fallback': the providers to try, in order (with 'fanout': the providers to ask). */
  models?: string[];
  /** A system message (instructions) to put before the prompt. */
  system?: string;
  /** A whole conversation instead of a prompt. */
  messages?: Message[];
  /** Cancels the request. */
  signal?: AbortSignal;
}

/** Options for complete(): the routing fields plus the OpenAI options it passes through untouched. */
export interface CompleteOptions {
  /** One model to use (default 'auto': the gateway picks, with failover). */
  model?: string;
  /** An ordered fallback list of models (ignored when `model` is set). */
  models?: string[];
  /** Omitted unless given: the provider's default applies. */
  temperature?: number;
  tools?: Tool[];
  tool_choice?: ToolChoice;
  response_format?: Record<string, unknown>;
  max_tokens?: number;
  stop?: string | string[];
  top_p?: number;
  seed?: number;
  /** Cancels the request. */
  signal?: AbortSignal;
}

const COMPLETE_OPTIONS = ['tools', 'tool_choice', 'response_format', 'max_tokens', 'stop', 'top_p', 'seed'] as const;
const COMPLETE_KEYS = new Set<string>([...COMPLETE_OPTIONS, 'model', 'models', 'temperature', 'signal']);

export interface ChatJsonOptions {
  requiredKeys?: string[];
  mode?: RoutingMode;
  /** How many times to ask in total if the answer has no valid JSON object. Default 2. */
  maxAttempts?: number;
  /** Default 0.2. */
  temperature?: number | null;
  signal?: AbortSignal;
}

// ---------------------------------------------------------------------------------------------------------
// Helpers (no network I/O)
// ---------------------------------------------------------------------------------------------------------
/** '…/webhook/baalebos-ai' + 'signup' -> '…/webhook/baalebos-ai-signup'. */
export function deriveUrl(apiUrl: string, suffix: string): string {
  return apiUrl.replace(/\/+$/, '') + '-' + suffix;
}

/**
 * [base, legacyUrl] for whichever form of gateway URL was configured:
 *   'https://gw/webhook/baalebos-ai' -> ['https://gw', 'https://gw/webhook/baalebos-ai']
 *   'https://gw' or 'https://gw/v1'  -> ['https://gw', 'https://gw/webhook/baalebos-ai']
 * /v1/chat/completions lives under base; signup and health stay next to the legacy URL.
 */
export function splitUrl(apiUrl: string): [string, string] {
  const url = new URL(apiUrl);
  const origin = `${url.protocol}//${url.host}`;
  const path = url.pathname.replace(/\/+$/, '');
  const trimmed = apiUrl.replace(/\/+$/, '');
  if (path.endsWith('/v1')) {
    const base = origin + path.slice(0, -'/v1'.length);
    return [base, base + LEGACY_PATH];
  }
  if (path.includes('/webhook/')) return [origin + path.slice(0, path.indexOf('/webhook/')), trimmed];
  if (path.split('/').pop() === 'baalebos-ai') return [origin + path.slice(0, path.lastIndexOf('/')), trimmed];
  return [origin + path, origin + path + LEGACY_PATH];
}

function resolveUrl(apiUrl?: string): string {
  const url = apiUrl || readEnv('BAALEBOS_API_URL') || DEFAULT_API_URL;
  if (!/^https?:\/\//.test(url)) {
    throw new BaalebosConfigError(`BAALEBOS_API_URL must start with http:// or https:// (got ${JSON.stringify(url)}).`);
  }
  return url;
}

function resolveStyle(apiStyle?: string): ApiStyle {
  const style = (apiStyle || readEnv('BAALEBOS_API_STYLE') || 'auto').trim().toLowerCase() as ApiStyle;
  if (!API_STYLES.includes(style)) {
    throw new BaalebosConfigError(
      `apiStyle / BAALEBOS_API_STYLE must be one of ${API_STYLES.join(', ')} (got ${JSON.stringify(style)}).`,
    );
  }
  return style;
}

function contentText(content: unknown): string {
  if (typeof content === 'string') return content;
  if (Array.isArray(content)) {
    return content.map((p) => (p && typeof p === 'object' && typeof p.text === 'string' ? p.text : '')).join('');
  }
  return content == null ? '' : String(content);
}

function buildMessages(prompt: string | undefined, options: ChatOptions): Message[] {
  const { system, messages } = options;
  let convo: Message[];
  if (messages !== undefined) {
    if (prompt !== undefined) throw new BaalebosConfigError('Pass either a prompt or messages, not both.');
    if (!Array.isArray(messages) || !messages.length || !messages.every((m) => m && typeof m === 'object')) {
      throw new BaalebosConfigError('messages must be a non-empty array of {role, content} objects.');
    }
    convo = [...messages];
  } else if (prompt === undefined || prompt === null) {
    throw new BaalebosConfigError('A prompt (or messages) is required.');
  } else {
    convo = [{ role: 'user', content: prompt }];
  }
  if (system) convo.unshift({ role: 'system', content: system });
  return convo;
}

/** A conversation as one prompt string, for the legacy API, which has no roles. */
function flatten(messages: Message[]): string {
  const roles = messages.map((m) => m.role);
  if (roles[roles.length - 1] === 'user' && roles.slice(0, -1).every((r) => r === 'system')) {
    return messages.map((m) => contentText(m.content).trim()).join('\n\n'); // instructions + one question
  }
  return messages
    .map((m) => {
      const role = String(m.role || 'user');
      return `${role.charAt(0).toUpperCase()}${role.slice(1).toLowerCase()}: ${contentText(m.content).trim()}`;
    })
    .join('\n\n');
}

function legacyPayload(prompt: string, mode: string, temperature: number | null, o: ChatOptions) {
  const body: Record<string, unknown> = { message: prompt, mode };
  if (temperature !== null) body.temperature = temperature;
  if (o.model) body.model = o.model;
  if (o.models?.length) body.models = o.models;
  return body;
}

/** The routing modes as /v1 sees them: `model` pins one provider, `models` is an ordered fallback list,
 *  anything else is model "auto". */
function v1Payload(messages: Message[], temperature: number | null, o: ChatOptions, stream: boolean) {
  const body: Record<string, unknown> = { model: o.model || 'auto', messages };
  if (o.models?.length && !o.model) body.models = [...o.models];
  if (temperature !== null) body.temperature = temperature;
  if (stream) body.stream = true;
  return body;
}

function completePayload(messages: Message[], options: CompleteOptions): Record<string, unknown> {
  if (!Array.isArray(messages) || !messages.length || !messages.every((m) => m && typeof m === 'object')) {
    throw new BaalebosConfigError('messages must be a non-empty array of OpenAI chat messages.');
  }
  const unknown = Object.keys(options).filter((k) => !COMPLETE_KEYS.has(k)).sort();
  if (unknown.length) throw new BaalebosConfigError(`Unsupported option(s) for complete(): ${unknown.join(', ')}.`);
  const body = v1Payload([...messages], options.temperature ?? null, options, false);
  for (const key of COMPLETE_OPTIONS) {
    if (options[key] !== undefined && options[key] !== null) body[key] = options[key];
  }
  return body;
}

function noV1(base: string): BaalebosConfigError {
  return new BaalebosConfigError(
    `complete() needs the OpenAI-compatible /v1 API, and the gateway at ${base} serves only the legacy API. ` +
      'Point BAALEBOS_API_URL at a gateway with /v1, or use chat().',
  );
}

function isObject(v: unknown): v is Record<string, any> {
  return !!v && typeof v === 'object' && !Array.isArray(v);
}

function messageFrom(data: unknown, text: string): string {
  if (isObject(data)) {
    const err = isObject(data.error) ? data.error.message : data.error;
    const found = data.message || err;
    if (found) return String(found);
  }
  return (text || '').slice(0, 200);
}

/** No /v1 route at all (n8n), as opposed to /v1 answering 404 itself, which carries an OpenAI error object. */
function isMissingRoute(status: number, data: unknown): boolean {
  return (status === 404 || status === 405) && !(isObject(data) && isObject(data.error));
}

/** The `code` of an OpenAI-style error object, e.g. 'unsupported_feature'. */
function errorCode(data: unknown): string | undefined {
  const code = isObject(data) && isObject(data.error) ? data.error.code : undefined;
  return code ? String(code) : undefined;
}

function raiseForStatus(status: number, message: string, url: string, data: unknown): never {
  const code = errorCode(data);
  if (status === 401) {
    throw new BaalebosAuthError(
      'The gateway rejected your API key. Unset BAALEBOS_API_KEY to use an auto-registered key, or check the key you supplied.',
      401,
      code,
    );
  }
  if (status === 429) {
    throw new BaalebosRateLimitError(message || 'Daily request limit reached; it resets at 00:00 UTC.', 429, code);
  }
  if (status === 400 || status === 413 || status === 422) {
    throw new BaalebosRequestError(message || `The gateway rejected the request (HTTP ${status}).`, status, code);
  }
  if (status === 404) {
    if (isObject(data) && isObject(data.error)) throw new BaalebosRequestError(message, 404, code); // /v1: unknown model
    throw new BaalebosUnavailableError(
      `Gateway endpoint not found (HTTP 404) at ${url}. The service may be down, or BAALEBOS_API_URL may be wrong.`,
      404,
    );
  }
  if (status >= 500) {
    throw new BaalebosUnavailableError(message || `The gateway is temporarily unavailable (HTTP ${status}).`, status, code);
  }
  throw new BaalebosAPIError(`Unexpected response from the gateway (HTTP ${status}): ${message}`, status, code);
}

/** The answer text from any shape the gateway has used: text, output, or data.choices[0].message.content. */
export function extractText(data: unknown): string {
  if (isObject(data)) {
    const text = data.text || data.output;
    if (text) return String(text);
    const content = data.data?.choices?.[0]?.message?.content;
    if (content) return String(content);
  }
  throw new BaalebosAPIError('The gateway answered but returned no text.', 200);
}

/** A /v1 chat.completion in the legacy response shape, so chatRaw() callers see the same keys on both APIs. */
function fromCompletion(data: Record<string, any>): ChatResponse {
  const message = (data.choices?.[0] ?? {}).message ?? {};
  const text = contentText(message.content) || null;
  const extra = isObject(data.x_baalebos) ? data.x_baalebos : {};
  const out: ChatResponse = {
    success: true,
    text,
    output: text,
    usedModel: data.model,
    provider: extra.provider,
    routingSummary: extra.routing,
    usage: data.usage,
    completion: data,
  };
  if (extra.warning) out.warning = extra.warning;
  return out;
}

/** One SSE line -> [done, pieces], or undefined for lines that carry nothing. */
function sseText(rawLine: string): [boolean, string[]] | undefined {
  const line = rawLine.trim();
  if (!line.startsWith('data:')) return undefined;
  const data = line.slice('data:'.length).trim();
  if (data === '[DONE]') return [true, []];
  let event: unknown;
  try {
    event = JSON.parse(data);
  } catch {
    return undefined;
  }
  if (!isObject(event)) return undefined;
  if (isObject(event.error)) {
    throw new BaalebosUnavailableError(
      `The answer stopped part-way: ${event.error.message || 'the provider failed'}`,
      502,
    );
  }
  const pieces: string[] = [];
  for (const choice of Array.isArray(event.choices) ? event.choices : []) {
    const content = choice?.delta?.content;
    if (content) pieces.push(String(content));
  }
  return [false, pieces];
}

const sleep = (ms: number) => new Promise((resolve) => setTimeout(resolve, ms));

/** A timeout that can be restarted (for streams: the wait for the next piece) and told apart from the
 *  caller's own abort. */
class Deadline {
  readonly controller = new AbortController();
  fired = false;
  private timer?: ReturnType<typeof setTimeout>;
  private readonly onAbort?: () => void;

  constructor(private readonly ms: number, private readonly signal?: AbortSignal) {
    if (signal) {
      if (signal.aborted) this.controller.abort(signal.reason);
      this.onAbort = () => this.controller.abort(signal.reason);
      signal.addEventListener('abort', this.onAbort, { once: true });
    }
    this.restart();
  }

  restart(): void {
    if (this.timer !== undefined) clearTimeout(this.timer);
    this.timer = setTimeout(() => {
      this.fired = true;
      this.controller.abort();
    }, this.ms);
  }

  /** Stop the clock without letting go of the caller's signal (a stream between pieces). */
  pause(): void {
    if (this.timer !== undefined) clearTimeout(this.timer);
    this.timer = undefined;
  }

  clear(): void {
    this.pause();
    if (this.signal && this.onAbort) this.signal.removeEventListener('abort', this.onAbort);
  }

  /** A typed error for a failure while this deadline was running. */
  failure(err: unknown, url: string, what: string): Error {
    if (this.fired) return new BaalebosConnectionError(`Request to ${url} timed out after ${this.ms / 1000}s.`);
    if (this.signal?.aborted) return err as Error; // the caller cancelled: pass their abort through
    return new BaalebosConnectionError(`${what}: ${describeNetworkError(err)}`);
  }
}

interface Sent {
  resp: Response;
  deadline: Deadline;
  key: string;
  url: string;
}

async function readBody(sent: Sent): Promise<{ text: string; data: unknown }> {
  let text: string;
  try {
    text = await sent.resp.text();
  } catch (err) {
    throw sent.deadline.failure(err, sent.url, 'The connection dropped while reading the answer');
  } finally {
    sent.deadline.clear();
  }
  let data: unknown;
  try {
    data = JSON.parse(text);
  } catch {
    data = undefined;
  }
  return { text, data };
}

async function parseSuccess(sent: Sent): Promise<Record<string, any>> {
  const { data } = await readBody(sent);
  if (!isObject(data)) throw new BaalebosUnavailableError('The gateway returned a non-JSON response.', sent.resp.status);
  return data;
}

async function* iterSse(sent: Sent): AsyncGenerator<string> {
  const body = sent.resp.body;
  if (!body) throw new BaalebosConnectionError('The gateway sent no stream.');
  const reader = body.getReader();
  const decoder = new TextDecoder();
  let buffer = '';
  let finished = false;
  try {
    for (;;) {
      let chunk: ReadableStreamReadResult<Uint8Array>;
      sent.deadline.restart(); // the timeout covers waiting for the gateway, not the caller's own work
      try {
        chunk = await reader.read();
      } catch (err) {
        throw sent.deadline.failure(err, sent.url, 'The connection dropped part-way through the answer');
      }
      sent.deadline.pause();
      buffer += chunk.done ? decoder.decode() : decoder.decode(chunk.value, { stream: true });
      const lines = buffer.split('\n');
      buffer = chunk.done ? '' : (lines.pop() ?? '');
      for (const line of lines) {
        const parsed = sseText(line);
        if (!parsed) continue;
        const [done, pieces] = parsed;
        for (const piece of pieces) yield piece;
        if (done) {
          finished = true;
          return;
        }
      }
      if (chunk.done) throw new BaalebosConnectionError('The stream ended before the answer was complete.');
    }
  } finally {
    sent.deadline.clear();
    if (!finished) {
      // an error, or the caller stopped early: release the connection
      reader.cancel().catch(() => undefined);
    }
    try {
      reader.releaseLock();
    } catch {
      /* already released */
    }
  }
}

function keyFromSignupResponse(status: number, data: unknown): string {
  if (status === 429) {
    throw new BaalebosRateLimitError(
      'Too many keys have been requested from your network today. Try again tomorrow, or set BAALEBOS_API_KEY if you already have a key.',
      429,
    );
  }
  if ([404, 502, 503, 504].includes(status)) {
    throw new BaalebosUnavailableError(
      `The signup endpoint is unavailable (HTTP ${status}). The gateway may be down, or BAALEBOS_API_URL may be wrong.`,
      status,
    );
  }
  if (status !== 200) throw new BaalebosAuthError(`Signup failed with HTTP ${status}.`, status);
  const key = isObject(data) ? data.api_key : undefined;
  if (!key || typeof key !== 'string') throw new BaalebosAuthError('The signup endpoint did not return an api_key.', 200);
  return key;
}

/** Where requests go, and which protocol this gateway turned out to speak. */
class Endpoints {
  readonly style: ApiStyle;
  readonly base: string;
  readonly legacyUrl: string;
  readonly v1Url: string;
  active?: 'v1' | 'legacy';

  constructor(apiUrl: string, apiStyle: ApiStyle | undefined, private readonly cache: EndpointCache) {
    this.style = resolveStyle(apiStyle);
    [this.base, this.legacyUrl] = splitUrl(apiUrl);
    this.v1Url = this.base + '/v1/chat/completions';
    if (this.style === 'auto') this.active = cache.isLegacy(this.base) ? 'legacy' : undefined;
    else this.active = this.style;
  }

  useV1(mode: string): boolean {
    // fanout (every provider answers) has no /v1 equivalent; the legacy API serves it on both backends
    return mode !== 'fanout' && this.active !== 'legacy';
  }

  /** Record what a /v1 attempt revealed. True means "no /v1 here: use the legacy API". */
  observe(status: number, data: unknown): boolean {
    if (this.style !== 'auto') return false;
    if (isMissingRoute(status, data)) {
      this.active = 'legacy';
      try {
        this.cache.rememberLegacy(this.base);
      } catch {
        /* only an optimisation */
      }
      return true;
    }
    // a bare 5xx may come from a proxy in front of either backend; an OpenAI error object can only be /v1
    if (status < 500 || (isObject(data) && isObject(data.error))) this.active = 'v1';
    return false;
  }
}

// ---------------------------------------------------------------------------------------------------------
// The client
// ---------------------------------------------------------------------------------------------------------
export class BaalebosAI {
  readonly apiUrl: string;
  readonly timeoutMs: number;
  readonly maxRetries: number;
  private readonly endpoints: Endpoints;
  private readonly keyStore: KeyStore;
  private readonly fetchImpl: typeof fetch;
  // A key we registered ourselves can be replaced automatically if the gateway stops recognising it (e.g.
  // after a database rebuild). A key you supplied is never swapped.
  private readonly managedKey: boolean;
  private key?: string;
  private pendingKey?: Promise<string>;

  constructor(options: BaalebosOptions = {}) {
    this.apiUrl = resolveUrl(options.apiUrl);
    this.timeoutMs = options.timeoutMs ?? 60_000;
    this.maxRetries = Math.max(0, options.maxRetries ?? 2);
    this.endpoints = new Endpoints(this.apiUrl, options.apiStyle, options.endpointCache ?? defaultEndpointCache());
    this.keyStore = options.keyStore ?? defaultKeyStore();
    const fetchImpl = options.fetch ?? (globalThis.fetch as typeof fetch | undefined);
    if (!fetchImpl) throw new BaalebosConfigError('No fetch available: use Node.js 18+ or pass options.fetch.');
    this.fetchImpl = fetchImpl;
    this.key = options.apiKey || readEnv('BAALEBOS_API_KEY') || undefined;
    this.managedKey = this.key === undefined;
  }

  /** The protocol in use: 'v1', 'legacy', or 'auto' while it is still undetermined. */
  get apiStyle(): ApiStyle {
    return this.endpoints.active ?? 'auto';
  }

  /** The key in use, registering one first if there is none yet. */
  async getApiKey(): Promise<string> {
    if (this.key) return this.key;
    if (!this.pendingKey) {
      // one registration however many requests are waiting for it
      this.pendingKey = (async () => {
        const saved = this.keyStore.load();
        if (saved) return saved;
        const key = await this.register();
        this.saveKey(key);
        return key;
      })().finally(() => {
        this.pendingKey = undefined;
      });
    }
    this.key = await this.pendingKey;
    return this.key;
  }

  private saveKey(key: string): void {
    try {
      this.keyStore.save(key);
    } catch {
      /* the key still works for this client; the next run registers another */
    }
  }

  private async register(): Promise<string> {
    const url = deriveUrl(this.endpoints.legacyUrl, 'signup');
    const deadline = new Deadline(15_000);
    let resp: Response;
    try {
      resp = await this.fetchImpl(url, { method: 'POST', signal: deadline.controller.signal });
    } catch (err) {
      deadline.clear();
      throw deadline.failure(err, url, `Could not reach the signup endpoint (${url})`);
    }
    const { data } = await readBody({ resp, deadline, key: '', url });
    return keyFromSignupResponse(resp.status, data);
  }

  /** Replace a registered key the gateway rejected. Concurrent requests that saw the same 401 share one. */
  private async reregister(rejected: string): Promise<void> {
    if (this.key !== rejected) return; // another request already replaced it
    if (!this.pendingKey) {
      this.pendingKey = (async () => {
        try {
          this.keyStore.forget();
        } catch {
          /* nothing saved */
        }
        const key = await this.register();
        this.saveKey(key);
        return key;
      })().finally(() => {
        this.pendingKey = undefined;
      });
    }
    this.key = await this.pendingKey;
  }

  private async post(url: string, payload: unknown, v1: boolean, signal?: AbortSignal): Promise<Sent> {
    let lastErr: unknown;
    for (let attempt = 0; attempt <= this.maxRetries; attempt++) {
      if (attempt) await sleep(500 * 2 ** (attempt - 1));
      const key = await this.getApiKey();
      const headers: Record<string, string> = { 'Content-Type': 'application/json' };
      if (v1) headers.Authorization = `Bearer ${key}`;
      else headers['x-api-key'] = key;
      const deadline = new Deadline(this.timeoutMs, signal);
      let resp: Response;
      try {
        resp = await this.fetchImpl(url, {
          method: 'POST',
          headers,
          body: JSON.stringify(payload),
          signal: deadline.controller.signal,
        });
      } catch (err) {
        deadline.clear();
        if (deadline.fired || signal?.aborted) throw deadline.failure(err, url, ''); // never replay these
        lastErr = err; // never reached the server: safe to try again
        continue;
      }
      if (RETRY_STATUSES.includes(resp.status) && attempt < this.maxRetries) {
        deadline.clear();
        resp.body?.cancel().catch(() => undefined);
        continue;
      }
      return { resp, deadline, key, url };
    }
    throw new BaalebosConnectionError(`Could not reach the gateway at ${url}: ${describeNetworkError(lastErr)}`);
  }

  /** POST with key re-registration. Returns a 200 response, undefined when auto mode finds no /v1 route, or
   *  throws the typed error. */
  private async send(url: string, payload: unknown, v1: boolean, signal?: AbortSignal): Promise<Sent | undefined> {
    let sent = await this.post(url, payload, v1, signal);
    let body = sent.resp.status !== 200 ? await readBody(sent) : undefined;
    if (v1 && body && this.endpoints.observe(sent.resp.status, body.data)) return undefined;
    if (v1 && !body) this.endpoints.observe(200, undefined);
    if (sent.resp.status === 401 && this.managedKey) {
      await this.reregister(sent.key);
      sent = await this.post(url, payload, v1, signal);
      body = sent.resp.status !== 200 ? await readBody(sent) : undefined;
    }
    if (body) raiseForStatus(sent.resp.status, messageFrom(body.data, body.text), url, body.data);
    return sent;
  }

  private async raw(
    convo: Message[],
    options: ChatOptions,
    temperature: number | null,
    legacyPrompt?: string,
  ): Promise<ChatResponse> {
    const mode = options.mode ?? 'auto';
    if (this.endpoints.useV1(mode)) {
      const sent = await this.send(this.endpoints.v1Url, v1Payload(convo, temperature, options, false), true, options.signal);
      if (sent) return fromCompletion(await parseSuccess(sent));
    }
    const prompt = legacyPrompt ?? flatten(convo);
    const sent = await this.send(
      this.endpoints.legacyUrl,
      legacyPayload(prompt, mode, temperature, options),
      false,
      options.signal,
    );
    return (await parseSuccess(sent!)) as ChatResponse;
  }

  /** The gateway's full answer: text, usedModel, provider, routingSummary, … On /v1 the OpenAI
   *  chat.completion object is also included, under `completion`. */
  async chatRaw(prompt?: string, options: ChatOptions = {}): Promise<ChatResponse> {
    const convo = buildMessages(prompt, options);
    const legacy = options.messages === undefined && !options.system ? prompt : undefined;
    return this.raw(convo, options, temperatureOf(options.temperature, 0.7), legacy);
  }

  /** A prompt (or options.messages) in, the answer text out. */
  async chat(prompt?: string, options: ChatOptions = {}): Promise<string> {
    return extractText(await this.chatRaw(prompt, options));
  }

  /**
   * The answer in pieces as they arrive:
   *
   *     for await (const piece of client.stream('write a haiku')) process.stdout.write(piece);
   *
   * The legacy API cannot stream, so there the whole answer arrives as one piece.
   */
  async *stream(prompt?: string, options: ChatOptions = {}): AsyncGenerator<string, void, undefined> {
    const convo = buildMessages(prompt, options);
    const temperature = temperatureOf(options.temperature, 0.7);
    if (this.endpoints.useV1(options.mode ?? 'auto')) {
      const sent = await this.send(this.endpoints.v1Url, v1Payload(convo, temperature, options, true), true, options.signal);
      if (sent) {
        yield* iterSse(sent);
        return;
      }
    }
    const legacy = options.messages === undefined && !options.system ? prompt : undefined;
    yield extractText(await this.raw(convo, options, temperature, legacy));
  }

  /**
   * Ask for a JSON object and get it back parsed. The instructions go in a system message (folded into the
   * prompt on the legacy API) and the answer is parsed leniently; if it still has no valid object it is asked
   * again, up to maxAttempts times in total. Throws BaalebosStructuredOutputError if it never does.
   */
  async chatJson<T extends Record<string, unknown> = Record<string, unknown>>(
    systemPrompt: string,
    userPrompt: string,
    options: ChatJsonOptions = {},
  ): Promise<T> {
    const convo = buildStructuredMessages(systemPrompt, userPrompt);
    const legacy = buildStructuredPrompt(systemPrompt, userPrompt);
    const chatOptions: ChatOptions = { mode: options.mode ?? 'auto', signal: options.signal };
    const temperature = temperatureOf(options.temperature, 0.2);
    let last: BaalebosStructuredOutputError | undefined;
    for (let i = 0; i < Math.max(1, options.maxAttempts ?? 2); i++) {
      try {
        const text = extractText(await this.raw(convo, chatOptions, temperature, legacy));
        return parseStructuredResponse(text, options.requiredKeys) as T;
      } catch (err) {
        if (!(err instanceof BaalebosStructuredOutputError)) throw err;
        last = err;
      }
    }
    throw last!;
  }

  /**
   * One OpenAI chat completion over /v1, returned untouched (`choices`, `usage`, `model`, …). Unlike chat(),
   * it passes OpenAI options through: `tools`, `tool_choice`, `response_format`, `max_tokens`, `stop`,
   * `top_p` and `seed`. It is what agents build on:
   *
   *     const done = await client.complete(messages, { tools, tool_choice: 'auto' });
   *     const calls = done.choices[0].message.tool_calls ?? [];
   *
   * Needs /v1: throws BaalebosConfigError on a gateway that serves only the legacy API. A gateway with no
   * provider able to call tools answers 400, a BaalebosRequestError with `code === 'unsupported_feature'`.
   */
  async complete(messages: Message[], options: CompleteOptions = {}): Promise<ChatCompletion> {
    const payload = completePayload(messages, options);
    if (this.endpoints.active === 'legacy') throw noV1(this.endpoints.base);
    const sent = await this.send(this.endpoints.v1Url, payload, true, options.signal);
    if (!sent) throw noV1(this.endpoints.base);
    return (await parseSuccess(sent)) as ChatCompletion;
  }

  /** The models the gateway offers (GET /v1/models, which counts no request against your quota). */
  async listModels(options: { signal?: AbortSignal } = {}): Promise<ModelInfo[]> {
    const url = this.endpoints.base + '/v1/models';
    const key = await this.getApiKey();
    const deadline = new Deadline(Math.min(this.timeoutMs, 15_000), options.signal);
    let resp: Response;
    try {
      resp = await this.fetchImpl(url, { headers: { Authorization: `Bearer ${key}` }, signal: deadline.controller.signal });
    } catch (err) {
      deadline.clear();
      throw deadline.failure(err, url, `Could not reach the gateway (${url})`);
    }
    const { data, text } = await readBody({ resp, deadline, key, url });
    if (resp.status !== 200) raiseForStatus(resp.status, messageFrom(data, text), url, data);
    return isObject(data) && Array.isArray(data.data) ? (data.data as ModelInfo[]) : [];
  }

  /** The gateway's health check. Needs no key. */
  async status(): Promise<Record<string, unknown>> {
    return checkStatus(this.endpoints.legacyUrl, { timeoutMs: Math.min(this.timeoutMs, 10_000), fetch: this.fetchImpl });
  }
}

function temperatureOf(value: number | null | undefined, fallback: number): number | null {
  return value === undefined ? fallback : value;
}

/** GET the gateway's health endpoint. Needs no key. */
export async function checkStatus(
  apiUrl?: string,
  options: { timeoutMs?: number; fetch?: typeof fetch } = {},
): Promise<Record<string, unknown>> {
  const url = deriveUrl(splitUrl(resolveUrl(apiUrl))[1], 'health');
  const fetchImpl = options.fetch ?? globalThis.fetch;
  const deadline = new Deadline(options.timeoutMs ?? 10_000);
  let resp: Response;
  try {
    resp = await fetchImpl(url, { signal: deadline.controller.signal });
  } catch (err) {
    deadline.clear();
    throw deadline.failure(err, url, `Could not reach the gateway (${url})`);
  }
  const { data } = await readBody({ resp, deadline, key: '', url });
  if (resp.status !== 200) {
    throw new BaalebosUnavailableError(`Health check failed with HTTP ${resp.status} (${url}).`, resp.status);
  }
  return isObject(data) ? data : { status: 'ok' };
}

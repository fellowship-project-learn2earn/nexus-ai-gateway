/** A chat message, as /v1/chat/completions takes it. `content` may also be OpenAI content parts. */
export interface Message {
  role: 'system' | 'user' | 'assistant' | (string & {});
  content: string | Array<{ type?: string; text?: string }>;
}

/**
 * How the gateway picks a provider:
 * - `auto`: the gateway's own order, with failover (the default);
 * - `manual`: exactly the provider named in `model`;
 * - `fallback`: the providers in `models`, tried in that order;
 * - `fanout`: every provider in `models` (or every provider) answers (the legacy API only; it is always sent there).
 * Other values are accepted and behave like `auto`.
 */
export type RoutingMode = 'auto' | 'manual' | 'fallback' | 'fanout' | (string & {});

/** Which wire protocol to speak: `auto` tries /v1 and falls back to the legacy API when there is none. */
export type ApiStyle = 'auto' | 'v1' | 'legacy';

/** The gateway's full answer. On /v1 the untouched OpenAI chat.completion object is under `completion`. */
export interface ChatResponse {
  success?: boolean;
  text?: string | null;
  output?: string | null;
  usedModel?: string;
  provider?: string;
  routingSummary?: unknown;
  usage?: { prompt_tokens?: number; completion_tokens?: number; total_tokens?: number } | null;
  completion?: Record<string, unknown>;
  warning?: string;
  [key: string]: unknown;
}

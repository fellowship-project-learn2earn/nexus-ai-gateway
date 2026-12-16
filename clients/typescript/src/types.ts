/** A chat message, as /v1/chat/completions takes it. `content` may also be OpenAI content parts. Assistant
 *  messages may carry `tool_calls` (content then null), and tool results use role 'tool' with `tool_call_id`. */
export interface Message {
  role: 'system' | 'user' | 'assistant' | 'tool' | (string & {});
  content: string | Array<{ type?: string; text?: string }> | null;
  tool_calls?: ToolCall[];
  tool_call_id?: string;
  name?: string;
}

/** A function the model may call (OpenAI format). `parameters` is a JSON Schema object. */
export interface Tool {
  type: 'function';
  function: { name: string; description?: string; parameters?: Record<string, unknown> };
}

export type ToolChoice = 'auto' | 'none' | 'required' | { type: 'function'; function: { name: string } };

/** A call the model asked for; `arguments` is a JSON string. */
export interface ToolCall {
  id: string;
  type: 'function';
  function: { name: string; arguments: string };
}

/** The OpenAI chat.completion object complete() returns. */
export interface ChatCompletion {
  id?: string;
  object?: string;
  model?: string;
  choices: Array<{
    index?: number;
    message: { role: string; content: string | null; tool_calls?: ToolCall[] };
    finish_reason?: string | null;
  }>;
  usage?: { prompt_tokens?: number; completion_tokens?: number; total_tokens?: number } | null;
  [key: string]: unknown;
}

/** One entry of GET /v1/models. */
export interface ModelInfo {
  id: string;
  object?: string;
  owned_by?: string;
  [key: string]: unknown;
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

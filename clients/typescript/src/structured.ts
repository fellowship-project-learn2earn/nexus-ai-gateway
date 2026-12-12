/**
 * Structured (JSON) output, as in the Python SDK. No fallback provider is guaranteed to obey "return only
 * JSON", so the instructions go in a system message (folded into the prompt on the legacy API) and a JSON
 * object is extracted leniently from whatever comes back: bare, fenced, surrounded by chatter, or next to
 * unrelated {braces}.
 */
import { BaalebosStructuredOutputError } from './errors';
import type { Message } from './types';

export const JSON_ONLY =
  'Respond with ONLY the JSON object described above. No markdown fences, no commentary before or after it.';

/** One prompt string, for the legacy API (it has no system role). */
export function buildStructuredPrompt(systemInstructions: string, userContent: string): string {
  return `${systemInstructions.trim()}\n\n${userContent.trim()}\n\n${JSON_ONLY}`;
}

/** A system + user message pair, for /v1/chat/completions. */
export function buildStructuredMessages(systemInstructions: string, userContent: string): Message[] {
  return [
    { role: 'system', content: `${systemInstructions.trim()}\n\n${JSON_ONLY}` },
    { role: 'user', content: userContent.trim() },
  ];
}

/** Every balanced {...} substring, in order of appearance. Braces inside strings don't count. */
function balancedCandidates(text: string): string[] {
  const out: string[] = [];
  for (let i = 0; i < text.length; i++) {
    if (text[i] !== '{') continue;
    let depth = 0;
    let inString = false;
    let escaped = false;
    for (let j = i; j < text.length; j++) {
      const ch = text[j];
      if (escaped) escaped = false;
      else if (ch === '\\') escaped = true;
      else if (ch === '"') inString = !inString;
      else if (!inString) {
        if (ch === '{') depth++;
        else if (ch === '}' && --depth === 0) {
          out.push(text.slice(i, j + 1));
          break;
        }
      }
    }
  }
  return out;
}

function asObject(text: string): Record<string, unknown> | undefined {
  try {
    const value = JSON.parse(text);
    return value && typeof value === 'object' && !Array.isArray(value) ? value : undefined;
  } catch {
    return undefined;
  }
}

/** The first JSON object found in rawText, or a BaalebosStructuredOutputError. */
export function extractJson(rawText: string): Record<string, unknown> {
  if (!rawText || !rawText.trim()) {
    throw new BaalebosStructuredOutputError('The response was empty; there is nothing to parse.');
  }
  const cleaned = rawText.trim().replace(/^```(?:json)?\s*|\s*```$/gm, '');
  const whole = asObject(cleaned);
  if (whole) return whole;
  for (const candidate of balancedCandidates(cleaned)) {
    const found = asObject(candidate);
    if (found) return found;
  }
  throw new BaalebosStructuredOutputError(
    `Could not find a JSON object in the response. It began: ${JSON.stringify(rawText.slice(0, 200))}`,
  );
}

/** extractJson, plus a check that every required key is present. */
export function parseStructuredResponse(rawText: string, requiredKeys?: string[]): Record<string, unknown> {
  const parsed = extractJson(rawText);
  const missing = (requiredKeys ?? []).filter((k) => !(k in parsed));
  if (missing.length) {
    throw new BaalebosStructuredOutputError(
      `The response is missing required fields ${JSON.stringify(missing)}; it has ${JSON.stringify(Object.keys(parsed).sort())}.`,
    );
  }
  return parsed;
}

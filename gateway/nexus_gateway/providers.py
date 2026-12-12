"""The provider pool and the adapters that speak each provider's API.

Every adapter takes an OpenAI-style chat request and returns OpenAI-style results:
- complete(): {"choices": [...], "usage": {...} | None}
- stream():   an async iterator of chat.completion.chunk-shaped dicts ({"choices": [{"delta": ...}]})

Seven providers already speak the OpenAI API and are proxied almost verbatim (streaming, tools and JSON mode
included). Gemini (generateContent / streamGenerateContent) and Cohere (v2 chat) are translated both ways,
including native streaming and tool calls.

As in the n8n gateway, each provider's model and URL can be overridden with <PREFIX>_MODEL / <PREFIX>_URL, and
providers without a key are skipped. <PREFIX>_SUPPORTS_TOOLS / <PREFIX>_SUPPORTS_JSON (1/0) and
<PREFIX>_CONTEXT_TOKENS override the capability flags and context window when a model is swapped.
"""
from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from typing import Any, AsyncIterator, Dict, List, Mapping, Optional

import httpx

from .errors import UpstreamError

# Fields forwarded to OpenAI-compatible providers. Anything else in the request is dropped rather than
# passed through, so a provider never rejects a request over a field it doesn't know.
OPENAI_FIELDS = (
    "messages", "temperature", "top_p", "max_tokens", "stop", "tools", "tool_choice", "response_format",
    "seed", "presence_penalty", "frequency_penalty", "parallel_tool_calls",
)


@dataclass(frozen=True)
class ProviderSpec:
    id: str
    provider: str
    kind: str  # "openai" | "gemini" | "cohere"
    key_env: str
    prefix: str
    default_url: str
    default_model: str
    supports_tools: bool
    supports_json: bool
    # Usable context in tokens (prompt + completion). Where a free tier caps requests below the model's own
    # window (Cerebras, GitHub Models), the free-tier limit is used.
    context_tokens: int
    max_temperature: float = 2.0


SPECS: List[ProviderSpec] = [
    ProviderSpec("groq-llama-3.3-70b", "groq", "openai", "GROQ_API_KEY", "GROQ",
                 "https://api.groq.com/openai/v1/chat/completions", "llama-3.3-70b-versatile", True, True, 131072),
    ProviderSpec("cerebras-llama3.1-8b", "cerebras", "openai", "CEREBRAS_API_KEY", "CEREBRAS",
                 "https://api.cerebras.ai/v1/chat/completions", "llama3.1-8b", True, True, 8192),
    ProviderSpec("openrouter-llama3.3-70b-free", "openrouter", "openai", "OPENROUTER_API_KEY", "OPENROUTER",
                 "https://openrouter.ai/api/v1/chat/completions", "meta-llama/llama-3.3-70b-instruct:free",
                 True, True, 131072),
    ProviderSpec("gemini-flash", "gemini", "gemini", "GOOGLE_API_KEY", "GEMINI",
                 "https://generativelanguage.googleapis.com/v1beta", "gemini-2.5-flash", True, True, 1048576),
    ProviderSpec("mistral-small", "mistral", "openai", "MISTRAL_API_KEY", "MISTRAL",
                 "https://api.mistral.ai/v1/chat/completions", "mistral-small-latest", True, True, 131072),
    ProviderSpec("cohere-command", "cohere", "cohere", "COHERE_API_KEY", "COHERE",
                 "https://api.cohere.com/v2/chat", "command-r-08-2024", True, True, 131072, max_temperature=1.0),
    ProviderSpec("github-gpt-4o-mini", "github-models", "openai", "GITHUB_TOKEN", "GITHUB",
                 "https://models.inference.ai.azure.com/chat/completions", "gpt-4o-mini", True, True, 8000),
    ProviderSpec("sambanova-llama3.1-8b", "sambanova", "openai", "SAMBANOVA_API_KEY", "SAMBANOVA",
                 "https://api.sambanova.ai/v1/chat/completions", "Meta-Llama-3.1-8B-Instruct", False, False, 16384),
    ProviderSpec("hf-qwen2.5-7b", "huggingface", "openai", "HF_API_KEY", "HF",
                 "https://router.huggingface.co/v1/chat/completions", "Qwen/Qwen2.5-7B-Instruct", False, False, 32768),
]

# Old ids that keep routing to their replacement. hf-mistral-7b has served Qwen2.5-7B since 1.1.0.
ALIASES: Dict[str, str] = {"hf-mistral-7b": "hf-qwen2.5-7b"}


def _int(env: Mapping[str, str], name: str, default: int) -> int:
    raw = (env.get(name) or "").strip()
    if not raw:
        return default
    if not raw.isdigit() or int(raw) <= 0:
        raise ValueError(f"{name} must be a positive integer (got {raw!r})")
    return int(raw)


def _flag(env: Mapping[str, str], name: str, default: bool) -> bool:
    raw = (env.get(name) or "").strip().lower()
    if raw in ("1", "true", "yes"):
        return True
    if raw in ("0", "false", "no"):
        return False
    return default


@dataclass(frozen=True)
class Provider:
    spec: ProviderSpec
    api_key: str
    url: str
    model: str
    supports_tools: bool
    supports_json: bool
    context_tokens: int

    @property
    def id(self) -> str:
        return self.spec.id

    @property
    def name(self) -> str:
        return self.spec.provider


def load_providers(env: Mapping[str, str]) -> List[Provider]:
    """Configured providers (those with a key), in fallback order."""
    out = []
    for s in SPECS:
        key = (env.get(s.key_env) or "").strip()
        if not key:
            continue
        out.append(Provider(
            spec=s, api_key=key,
            url=(env.get(f"{s.prefix}_URL") or s.default_url).strip(),
            model=(env.get(f"{s.prefix}_MODEL") or s.default_model).strip(),
            supports_tools=_flag(env, f"{s.prefix}_SUPPORTS_TOOLS", s.supports_tools),
            supports_json=_flag(env, f"{s.prefix}_SUPPORTS_JSON", s.supports_json),
            context_tokens=_int(env, f"{s.prefix}_CONTEXT_TOKENS", s.context_tokens),
        ))
    return out


# --------------------------------------------------------------------------------------------------
# Shared helpers
# --------------------------------------------------------------------------------------------------
def _retry_after(resp: httpx.Response) -> Optional[float]:
    raw = resp.headers.get("retry-after")
    if not raw:
        return None
    try:
        return max(0.0, float(raw))
    except ValueError:
        return None  # HTTP-date form: fall back to the default cooldown


async def _raise_for_status(resp: httpx.Response) -> None:
    if resp.status_code == 200:
        return
    try:
        detail = (await resp.aread()).decode("utf-8", "replace")[:300]
    except httpx.HTTPError:
        detail = ""
    raise UpstreamError(f"HTTP {resp.status_code}: {detail}", resp.status_code, _retry_after(resp))


def _clamp_temperature(req: Mapping[str, Any], limit: float) -> Optional[float]:
    t = req.get("temperature")
    if isinstance(t, bool) or not isinstance(t, (int, float)):
        return None
    return min(max(float(t), 0.0), limit)


def content_text(content: Any) -> str:
    """Text of a message's content: a string, or the text parts of a content-part list."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(p.get("text", "") for p in content if isinstance(p, dict) and p.get("type") == "text")
    return str(content)


def _wants_json(req: Mapping[str, Any]) -> bool:
    rf = req.get("response_format")
    return isinstance(rf, dict) and rf.get("type") in ("json_object", "json_schema")


def _stop_list(req: Mapping[str, Any]) -> Optional[List[str]]:
    stop = req.get("stop")
    if isinstance(stop, str):
        return [stop]
    if isinstance(stop, list) and all(isinstance(s, str) for s in stop):
        return stop
    return None


def estimate_tokens(req: Mapping[str, Any]) -> int:
    """Rough prompt size in tokens (about 4 characters per token, plus per-message overhead). Deliberately
    simple: it only has to keep clearly oversized requests away from small-context providers."""
    chars = sum(len(content_text(m.get("content"))) + len(json.dumps(m.get("tool_calls") or ""))
                for m in req["messages"])
    if req.get("tools"):
        chars += len(json.dumps(req["tools"]))
    return chars // 4 + 4 * len(req["messages"])


def _call_id() -> str:
    return f"call_{uuid.uuid4().hex[:24]}"


async def _sse_data(resp: httpx.Response, state: Optional[dict] = None) -> AsyncIterator[Any]:
    """JSON payloads of an SSE stream's data lines, stopping at [DONE] (recorded as state["done"])."""
    async for line in resp.aiter_lines():
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if not payload:
            continue
        if payload == "[DONE]":
            if state is not None:
                state["done"] = True
            return
        try:
            yield json.loads(payload)
        except ValueError as exc:
            raise UpstreamError("malformed stream chunk") from exc


def _net_error(exc: httpx.HTTPError) -> UpstreamError:
    kind = "timeout" if isinstance(exc, httpx.TimeoutException) else "network error"
    return UpstreamError(f"{kind}: {type(exc).__name__}")


# --------------------------------------------------------------------------------------------------
# OpenAI-compatible providers
# --------------------------------------------------------------------------------------------------
def _openai_body(p: Provider, req: Mapping[str, Any], stream: bool) -> dict:
    body = {k: req[k] for k in OPENAI_FIELDS if k in req and req[k] is not None}
    body["model"] = p.model
    t = _clamp_temperature(req, p.spec.max_temperature)
    if t is None:
        body.pop("temperature", None)
    else:
        body["temperature"] = t
    if stream:
        body["stream"] = True
    return body


def _openai_headers(p: Provider) -> dict:
    return {"Authorization": f"Bearer {p.api_key}", "Content-Type": "application/json"}


async def openai_complete(p: Provider, http: httpx.AsyncClient, req: Mapping[str, Any], timeout: float) -> dict:
    try:
        resp = await http.post(p.url, json=_openai_body(p, req, False), headers=_openai_headers(p), timeout=timeout)
    except httpx.HTTPError as exc:
        raise _net_error(exc) from exc
    await _raise_for_status(resp)
    try:
        data = resp.json()
        choice = data["choices"][0]
        message = choice["message"]
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        raise UpstreamError("malformed response") from exc
    if not message.get("content") and not message.get("tool_calls"):
        raise UpstreamError("empty response")
    return {"choices": data["choices"], "usage": data.get("usage")}


async def openai_stream(p: Provider, http: httpx.AsyncClient, req: Mapping[str, Any],
                        timeout: float) -> AsyncIterator[dict]:
    try:
        async with http.stream("POST", p.url, json=_openai_body(p, req, True), headers=_openai_headers(p),
                               timeout=timeout) as resp:
            await _raise_for_status(resp)
            state: dict = {}
            finished = False
            async for chunk in _sse_data(resp, state):
                if isinstance(chunk, dict) and chunk.get("error"):
                    raise UpstreamError(f"error in stream: {str(chunk['error'])[:300]}")
                if isinstance(chunk, dict) and (chunk.get("choices") or chunk.get("usage")):
                    choices = chunk.get("choices") or []
                    finished = finished or any(isinstance(c, dict) and c.get("finish_reason") for c in choices)
                    yield {"choices": choices, "usage": chunk.get("usage")}
            # Neither [DONE] nor a finish_reason: the provider hung up part-way. Passing that on as a complete
            # answer would hide the truncation from the client.
            if not (finished or state.get("done")):
                raise UpstreamError("stream ended before the answer was complete")
    except httpx.HTTPError as exc:
        raise _net_error(exc) from exc


# --------------------------------------------------------------------------------------------------
# Tool-call helpers shared by the translated providers
# --------------------------------------------------------------------------------------------------
def _parse_args(arguments: Any) -> dict:
    if isinstance(arguments, dict):
        return arguments
    try:
        value = json.loads(arguments or "{}")
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _tool_names_by_id(messages: List[Mapping[str, Any]]) -> Dict[str, str]:
    names = {}
    for m in messages:
        for tc in m.get("tool_calls") or []:
            if isinstance(tc, dict) and tc.get("id"):
                names[tc["id"]] = (tc.get("function") or {}).get("name", "")
    return names


def _forced_tool(req: Mapping[str, Any]) -> Optional[str]:
    tc = req.get("tool_choice")
    if isinstance(tc, dict):
        return (tc.get("function") or {}).get("name")
    return None


def _delta_tool_call(index: int, call_id: str, name: str, arguments: str) -> dict:
    return {"index": index, "id": call_id, "type": "function", "function": {"name": name, "arguments": arguments}}


# --------------------------------------------------------------------------------------------------
# Gemini (generateContent / streamGenerateContent)
# --------------------------------------------------------------------------------------------------
_GEMINI_FINISH = {"STOP": "stop", "MAX_TOKENS": "length", "SAFETY": "content_filter", "RECITATION": "content_filter",
                  "PROHIBITED_CONTENT": "content_filter", "BLOCKLIST": "content_filter", "SPII": "content_filter"}
# JSON Schema keywords Gemini's OpenAPI-subset schema rejects.
_GEMINI_SCHEMA_DROP = {"$schema", "$id", "$ref", "$defs", "definitions", "additionalProperties", "default",
                       "examples", "title", "const", "patternProperties", "unevaluatedProperties", "strict"}


def gemini_schema(schema: Any) -> Any:
    if isinstance(schema, dict):
        return {k: gemini_schema(v) for k, v in schema.items() if k not in _GEMINI_SCHEMA_DROP}
    if isinstance(schema, list):
        return [gemini_schema(v) for v in schema]
    return schema


def _gemini_contents(messages: List[Mapping[str, Any]]) -> tuple[List[dict], List[str]]:
    system: List[str] = []
    contents: List[dict] = []
    names = _tool_names_by_id(messages)

    def add(role: str, parts: List[dict]) -> None:
        if not parts:
            return
        if contents and contents[-1]["role"] == role:  # Gemini wants alternating turns: merge neighbours
            contents[-1]["parts"].extend(parts)
        else:
            contents.append({"role": role, "parts": parts})

    for m in messages:
        role, text = m["role"], content_text(m.get("content"))
        if role in ("system", "developer"):
            system.append(text)
        elif role == "assistant":
            parts = [{"text": text}] if text else []
            for tc in m.get("tool_calls") or []:
                fn = tc.get("function") or {}
                parts.append({"functionCall": {"name": fn.get("name", ""), "args": _parse_args(fn.get("arguments"))}})
            add("model", parts)
        elif role == "tool":
            try:
                result = json.loads(text)
            except ValueError:
                result = text
            response = result if isinstance(result, dict) else {"result": result}
            add("user", [{"functionResponse": {"name": names.get(m.get("tool_call_id"), m.get("name", "")),
                                               "response": response}}])
        else:
            add("user", [{"text": text}])
    return contents, system


def _gemini_body(p: Provider, req: Mapping[str, Any]) -> dict:
    contents, system = _gemini_contents(req["messages"])
    body: dict = {"contents": contents}
    if system:
        body["systemInstruction"] = {"parts": [{"text": "\n\n".join(system)}]}
    gen: dict = {}
    t = _clamp_temperature(req, p.spec.max_temperature)
    if t is not None:
        gen["temperature"] = t
    if isinstance(req.get("top_p"), (int, float)):
        gen["topP"] = req["top_p"]
    if isinstance(req.get("max_tokens"), int):
        gen["maxOutputTokens"] = req["max_tokens"]
    stop = _stop_list(req)
    if stop:
        gen["stopSequences"] = stop
    if _wants_json(req):
        gen["responseMimeType"] = "application/json"
    if gen:
        body["generationConfig"] = gen
    tools = [t["function"] for t in req.get("tools") or [] if isinstance(t, dict) and t.get("type") == "function"]
    if tools:
        body["tools"] = [{"functionDeclarations": [
            {k: (gemini_schema(v) if k == "parameters" else v) for k, v in fn.items()
             if k in ("name", "description", "parameters")} for fn in tools]}]
        choice, forced = req.get("tool_choice"), _forced_tool(req)
        mode = {"none": "NONE", "required": "ANY", "auto": "AUTO"}.get(choice) if isinstance(choice, str) else None
        if forced:
            body["toolConfig"] = {"functionCallingConfig": {"mode": "ANY", "allowedFunctionNames": [forced]}}
        elif mode:
            body["toolConfig"] = {"functionCallingConfig": {"mode": mode}}
    return body


def _gemini_usage(meta: Optional[dict]) -> Optional[dict]:
    if not meta:
        return None
    return {"prompt_tokens": meta.get("promptTokenCount", 0),
            "completion_tokens": meta.get("candidatesTokenCount", 0),
            "total_tokens": meta.get("totalTokenCount", 0)}


def _gemini_parts(data: dict) -> tuple[str, List[dict], Optional[str]]:
    """(text, function calls, raw finishReason) of one generateContent response or stream chunk."""
    cands = data.get("candidates") or []
    if not cands:
        return "", [], None
    cand = cands[0]
    parts = ((cand.get("content") or {}).get("parts")) or []
    text = "".join(part.get("text", "") for part in parts if not part.get("thought"))
    calls = [part["functionCall"] for part in parts if isinstance(part.get("functionCall"), dict)]
    return text, calls, cand.get("finishReason")


def _gemini_url(p: Provider, method: str) -> str:
    return f"{p.url.rstrip('/')}/models/{p.model}:{method}"


def _gemini_headers(p: Provider) -> dict:
    return {"x-goog-api-key": p.api_key, "Content-Type": "application/json"}


async def gemini_complete(p: Provider, http: httpx.AsyncClient, req: Mapping[str, Any], timeout: float) -> dict:
    try:
        resp = await http.post(_gemini_url(p, "generateContent"), json=_gemini_body(p, req), timeout=timeout,
                               headers=_gemini_headers(p))
    except httpx.HTTPError as exc:
        raise _net_error(exc) from exc
    await _raise_for_status(resp)
    try:
        data = resp.json()
        text, calls, finish = _gemini_parts(data)
    except (ValueError, AttributeError, TypeError) as exc:
        raise UpstreamError("malformed response") from exc
    if not text and not calls:
        raise UpstreamError(f"empty response (finishReason={finish})")
    message: dict = {"role": "assistant", "content": text or None}
    if calls:
        message["tool_calls"] = [{"id": _call_id(), "type": "function",
                                  "function": {"name": c.get("name", ""), "arguments": json.dumps(c.get("args") or {})}}
                                 for c in calls]
    reason = "tool_calls" if calls else _GEMINI_FINISH.get(finish, "stop")
    return {"choices": [{"index": 0, "message": message, "finish_reason": reason}],
            "usage": _gemini_usage(data.get("usageMetadata"))}


async def gemini_stream(p: Provider, http: httpx.AsyncClient, req: Mapping[str, Any],
                        timeout: float) -> AsyncIterator[dict]:
    url = _gemini_url(p, "streamGenerateContent") + "?alt=sse"
    try:
        async with http.stream("POST", url, json=_gemini_body(p, req), headers=_gemini_headers(p),
                               timeout=timeout) as resp:
            await _raise_for_status(resp)
            role_sent, calls_seen, finish, usage = False, 0, None, None
            async for data in _sse_data(resp):
                if not isinstance(data, dict):
                    continue
                if data.get("error"):
                    raise UpstreamError(f"error in stream: {str(data['error'])[:300]}")
                text, calls, raw_finish = _gemini_parts(data)
                usage = _gemini_usage(data.get("usageMetadata")) or usage
                finish = raw_finish or finish
                delta: dict = {}
                if not role_sent and (text or calls):
                    delta["role"] = "assistant"
                    role_sent = True
                if text:
                    delta["content"] = text
                if calls:
                    delta["tool_calls"] = [_delta_tool_call(calls_seen + i, _call_id(), c.get("name", ""),
                                                            json.dumps(c.get("args") or {}))
                                           for i, c in enumerate(calls)]
                    calls_seen += len(calls)
                if delta:
                    yield {"choices": [{"index": 0, "delta": delta, "finish_reason": None}]}
            if not role_sent:
                raise UpstreamError(f"empty response (finishReason={finish})")
            if finish is None:  # Gemini marks its last chunk with finishReason; without it the stream was cut
                raise UpstreamError("stream ended before the answer was complete")
            reason = "tool_calls" if calls_seen else _GEMINI_FINISH.get(finish, "stop")
            yield {"choices": [{"index": 0, "delta": {}, "finish_reason": reason}], "usage": usage}
    except httpx.HTTPError as exc:
        raise _net_error(exc) from exc


# --------------------------------------------------------------------------------------------------
# Cohere (v2 chat)
# --------------------------------------------------------------------------------------------------
_COHERE_FINISH = {"COMPLETE": "stop", "STOP_SEQUENCE": "stop", "MAX_TOKENS": "length", "TOOL_CALL": "tool_calls",
                  "ERROR": "stop"}


def _cohere_messages(messages: List[Mapping[str, Any]]) -> List[dict]:
    out = []
    for m in messages:
        role, text = m["role"], content_text(m.get("content"))
        if role in ("system", "developer"):
            out.append({"role": "system", "content": text})
        elif role == "assistant":
            msg: dict = {"role": "assistant"}
            calls = [{"id": tc.get("id") or _call_id(), "type": "function",
                      "function": {"name": (tc.get("function") or {}).get("name", ""),
                                   "arguments": (tc.get("function") or {}).get("arguments") or "{}"}}
                     for tc in m.get("tool_calls") or []]
            if calls:
                msg["tool_calls"] = calls
                if text:
                    msg["tool_plan"] = text
            else:
                msg["content"] = text
            out.append(msg)
        elif role == "tool":
            out.append({"role": "tool", "tool_call_id": m.get("tool_call_id", ""), "content": text})
        else:
            out.append({"role": "user", "content": text})
    return out


def _cohere_body(p: Provider, req: Mapping[str, Any], stream: bool = False) -> dict:
    body: dict = {"model": p.model, "messages": _cohere_messages(req["messages"])}
    t = _clamp_temperature(req, p.spec.max_temperature)
    if t is not None:
        body["temperature"] = t
    if isinstance(req.get("max_tokens"), int):
        body["max_tokens"] = req["max_tokens"]
    if isinstance(req.get("top_p"), (int, float)):
        body["p"] = req["top_p"]
    stop = _stop_list(req)
    if stop:
        body["stop_sequences"] = stop
    if _wants_json(req):
        body["response_format"] = {"type": "json_object"}
    tools = [t for t in req.get("tools") or [] if isinstance(t, dict) and t.get("type") == "function"]
    forced = _forced_tool(req)
    if forced:  # Cohere can require a tool call but not name one: offer only the named tool
        tools = [t for t in tools if (t.get("function") or {}).get("name") == forced]
    if tools:
        body["tools"] = [{"type": "function", "function": {k: v for k, v in t["function"].items()
                                                           if k in ("name", "description", "parameters")}}
                         for t in tools]
        choice = req.get("tool_choice")
        if forced or choice == "required":
            body["tool_choice"] = "REQUIRED"
        elif choice == "none":
            body["tool_choice"] = "NONE"
    if stream:
        body["stream"] = True
    return body


def _cohere_usage(usage: Optional[dict]) -> Optional[dict]:
    tokens = (usage or {}).get("tokens") or (usage or {}).get("billed_units") or {}
    if not tokens:
        return None
    i, o = int(tokens.get("input_tokens", 0)), int(tokens.get("output_tokens", 0))
    return {"prompt_tokens": i, "completion_tokens": o, "total_tokens": i + o}


async def cohere_complete(p: Provider, http: httpx.AsyncClient, req: Mapping[str, Any], timeout: float) -> dict:
    try:
        resp = await http.post(p.url, json=_cohere_body(p, req), headers=_openai_headers(p), timeout=timeout)
    except httpx.HTTPError as exc:
        raise _net_error(exc) from exc
    await _raise_for_status(resp)
    try:
        data = resp.json()
        msg = data["message"]
        text = "".join(c.get("text", "") for c in msg.get("content") or [] if c.get("type", "text") == "text")
        calls = [{"id": tc.get("id") or _call_id(), "type": "function",
                  "function": {"name": tc["function"]["name"], "arguments": tc["function"].get("arguments") or "{}"}}
                 for tc in msg.get("tool_calls") or []]
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise UpstreamError("malformed response") from exc
    if not text and not calls:
        raise UpstreamError("empty response")
    message: dict = {"role": "assistant", "content": text or None}
    if calls:
        message["tool_calls"] = calls
    reason = "tool_calls" if calls else _COHERE_FINISH.get(data.get("finish_reason"), "stop")
    return {"choices": [{"index": 0, "message": message, "finish_reason": reason}],
            "usage": _cohere_usage(data.get("usage"))}


async def cohere_stream(p: Provider, http: httpx.AsyncClient, req: Mapping[str, Any],
                        timeout: float) -> AsyncIterator[dict]:
    """Cohere v2 streams typed events: content-delta, tool-call-start / -delta, message-end."""
    try:
        async with http.stream("POST", p.url, json=_cohere_body(p, req, stream=True), headers=_openai_headers(p),
                               timeout=timeout) as resp:
            await _raise_for_status(resp)
            role_sent, tool_index, produced = False, -1, False

            def chunk(delta: dict, finish: Optional[str] = None, usage: Optional[dict] = None) -> dict:
                nonlocal role_sent
                if not role_sent and delta:
                    delta = {"role": "assistant", **delta}
                    role_sent = True
                out: dict = {"choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
                if usage:
                    out["usage"] = usage
                return out

            async for event in _sse_data(resp):
                if not isinstance(event, dict):
                    continue
                kind = event.get("type")
                delta_msg = ((event.get("delta") or {}).get("message")) or {}
                if kind == "content-delta":
                    text = ((delta_msg.get("content") or {}).get("text")) or ""
                    if text:
                        produced = True
                        yield chunk({"content": text})
                elif kind == "tool-call-start":
                    tc = delta_msg.get("tool_calls") or {}
                    fn = tc.get("function") or {}
                    tool_index += 1
                    produced = True
                    yield chunk({"tool_calls": [_delta_tool_call(tool_index, tc.get("id") or _call_id(),
                                                                 fn.get("name", ""), fn.get("arguments") or "")]})
                elif kind == "tool-call-delta":
                    args = (((delta_msg.get("tool_calls") or {}).get("function")) or {}).get("arguments") or ""
                    if args and tool_index >= 0:
                        yield chunk({"tool_calls": [{"index": tool_index, "function": {"arguments": args}}]})
                elif kind == "message-end":
                    if not produced:
                        raise UpstreamError("empty response")
                    d = event.get("delta") or {}
                    if d.get("error"):
                        raise UpstreamError(f"error in stream: {str(d['error'])[:300]}")
                    reason = "tool_calls" if tool_index >= 0 else _COHERE_FINISH.get(d.get("finish_reason"), "stop")
                    yield chunk({}, reason, _cohere_usage(d.get("usage")))
                    return
            if not produced:
                raise UpstreamError("empty response")
            # every complete Cohere stream ends with message-end; without it the answer was cut off
            raise UpstreamError("stream ended before the answer was complete")
    except httpx.HTTPError as exc:
        raise _net_error(exc) from exc


# --------------------------------------------------------------------------------------------------
# Dispatch
# --------------------------------------------------------------------------------------------------
_COMPLETE = {"openai": openai_complete, "gemini": gemini_complete, "cohere": cohere_complete}
_STREAM = {"openai": openai_stream, "gemini": gemini_stream, "cohere": cohere_stream}


async def complete(p: Provider, http: httpx.AsyncClient, req: Mapping[str, Any], timeout: float) -> dict:
    return await _COMPLETE[p.spec.kind](p, http, req, timeout)


def stream(p: Provider, http: httpx.AsyncClient, req: Mapping[str, Any], timeout: float) -> AsyncIterator[dict]:
    return _STREAM[p.spec.kind](p, http, req, timeout)

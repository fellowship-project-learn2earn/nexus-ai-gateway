"""The provider pool and the adapters that speak each provider's API.

Every adapter takes an OpenAI-style chat request and returns OpenAI-style results:
- complete(): {"choices": [...], "usage": {...} | None}
- stream():   an async iterator of chat.completion.chunk-shaped dicts ({"choices": [{"delta": ...}]})

Seven providers already speak the OpenAI API and are proxied almost verbatim (streaming, tools and JSON mode
included). Gemini and Cohere are translated; their streams are emulated from a complete response (one content
chunk, then the finish), which is correct for clients but gives no time-to-first-token benefit yet.

As in the n8n gateway, each provider's model and URL can be overridden with <PREFIX>_MODEL / <PREFIX>_URL, and
providers without a key are skipped. <PREFIX>_SUPPORTS_TOOLS / <PREFIX>_SUPPORTS_JSON (1/0) override the
capability flags when a model is swapped.
"""
from __future__ import annotations

import json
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
    max_temperature: float = 2.0


SPECS: List[ProviderSpec] = [
    ProviderSpec("groq-llama-3.3-70b", "groq", "openai", "GROQ_API_KEY", "GROQ",
                 "https://api.groq.com/openai/v1/chat/completions", "llama-3.3-70b-versatile", True, True),
    ProviderSpec("cerebras-llama3.1-8b", "cerebras", "openai", "CEREBRAS_API_KEY", "CEREBRAS",
                 "https://api.cerebras.ai/v1/chat/completions", "llama3.1-8b", True, True),
    ProviderSpec("openrouter-llama3.3-70b-free", "openrouter", "openai", "OPENROUTER_API_KEY", "OPENROUTER",
                 "https://openrouter.ai/api/v1/chat/completions", "meta-llama/llama-3.3-70b-instruct:free",
                 True, True),
    ProviderSpec("gemini-flash", "gemini", "gemini", "GOOGLE_API_KEY", "GEMINI",
                 "https://generativelanguage.googleapis.com/v1beta", "gemini-2.5-flash", False, True),
    ProviderSpec("mistral-small", "mistral", "openai", "MISTRAL_API_KEY", "MISTRAL",
                 "https://api.mistral.ai/v1/chat/completions", "mistral-small-latest", True, True),
    ProviderSpec("cohere-command", "cohere", "cohere", "COHERE_API_KEY", "COHERE",
                 "https://api.cohere.com/v2/chat", "command-r-08-2024", False, True, max_temperature=1.0),
    ProviderSpec("github-gpt-4o-mini", "github-models", "openai", "GITHUB_TOKEN", "GITHUB",
                 "https://models.inference.ai.azure.com/chat/completions", "gpt-4o-mini", True, True),
    ProviderSpec("sambanova-llama3.1-8b", "sambanova", "openai", "SAMBANOVA_API_KEY", "SAMBANOVA",
                 "https://api.sambanova.ai/v1/chat/completions", "Meta-Llama-3.1-8B-Instruct", False, False),
    ProviderSpec("hf-qwen2.5-7b", "huggingface", "openai", "HF_API_KEY", "HF",
                 "https://router.huggingface.co/v1/chat/completions", "Qwen/Qwen2.5-7B-Instruct", False, False),
]

# Old ids that keep routing to their replacement. hf-mistral-7b has served Qwen2.5-7B since 1.1.0.
ALIASES: Dict[str, str] = {"hf-mistral-7b": "hf-qwen2.5-7b"}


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


def _net_error(exc: httpx.HTTPError) -> UpstreamError:
    kind = "timeout" if isinstance(exc, httpx.TimeoutException) else "network error"
    return UpstreamError(f"{kind}: {type(exc).__name__}")


def _single_chunk_stream(result: dict) -> AsyncIterator[dict]:
    """Emulated stream for providers whose adapter has no native streaming yet."""
    async def gen() -> AsyncIterator[dict]:
        choice = result["choices"][0]
        msg = choice["message"]
        yield {"choices": [{"index": 0, "delta": {"role": "assistant", "content": msg.get("content") or ""},
                            "finish_reason": None}]}
        yield {"choices": [{"index": 0, "delta": {}, "finish_reason": choice.get("finish_reason") or "stop"}],
               "usage": result.get("usage")}
    return gen()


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
            async for line in resp.aiter_lines():
                if not line.startswith("data:"):
                    continue
                payload = line[5:].strip()
                if payload == "[DONE]":
                    return
                try:
                    chunk = json.loads(payload)
                except ValueError as exc:
                    raise UpstreamError("malformed stream chunk") from exc
                if isinstance(chunk, dict) and chunk.get("error"):
                    raise UpstreamError(f"error in stream: {str(chunk['error'])[:300]}")
                if isinstance(chunk, dict) and (chunk.get("choices") or chunk.get("usage")):
                    yield {"choices": chunk.get("choices") or [], "usage": chunk.get("usage")}
    except httpx.HTTPError as exc:
        raise _net_error(exc) from exc


# --------------------------------------------------------------------------------------------------
# Gemini (generateContent)
# --------------------------------------------------------------------------------------------------
_GEMINI_FINISH = {"STOP": "stop", "MAX_TOKENS": "length", "SAFETY": "content_filter", "RECITATION": "content_filter"}


def _gemini_body(p: Provider, req: Mapping[str, Any]) -> dict:
    system, contents = [], []
    for m in req["messages"]:
        text = content_text(m.get("content"))
        if m["role"] in ("system", "developer"):
            system.append(text)
        else:
            role = "model" if m["role"] == "assistant" else "user"
            contents.append({"role": role, "parts": [{"text": text}]})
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
    return body


async def gemini_complete(p: Provider, http: httpx.AsyncClient, req: Mapping[str, Any], timeout: float) -> dict:
    url = f"{p.url.rstrip('/')}/models/{p.model}:generateContent"
    try:
        resp = await http.post(url, json=_gemini_body(p, req), timeout=timeout,
                               headers={"x-goog-api-key": p.api_key, "Content-Type": "application/json"})
    except httpx.HTTPError as exc:
        raise _net_error(exc) from exc
    await _raise_for_status(resp)
    try:
        data = resp.json()
        cand = data["candidates"][0]
        text = "".join(part.get("text", "") for part in cand["content"]["parts"])
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        raise UpstreamError("malformed response") from exc
    if not text:
        raise UpstreamError("empty response")
    meta = data.get("usageMetadata") or {}
    usage = None
    if meta:
        usage = {"prompt_tokens": meta.get("promptTokenCount", 0),
                 "completion_tokens": meta.get("candidatesTokenCount", 0),
                 "total_tokens": meta.get("totalTokenCount", 0)}
    return {"choices": [{"index": 0, "message": {"role": "assistant", "content": text},
                         "finish_reason": _GEMINI_FINISH.get(cand.get("finishReason"), "stop")}],
            "usage": usage}


# --------------------------------------------------------------------------------------------------
# Cohere (v2 chat)
# --------------------------------------------------------------------------------------------------
_COHERE_FINISH = {"COMPLETE": "stop", "STOP_SEQUENCE": "stop", "MAX_TOKENS": "length"}


def _cohere_body(p: Provider, req: Mapping[str, Any]) -> dict:
    messages = []
    for m in req["messages"]:
        role = "system" if m["role"] in ("system", "developer") else m["role"]
        messages.append({"role": role, "content": content_text(m.get("content"))})
    body: dict = {"model": p.model, "messages": messages}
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
    return body


async def cohere_complete(p: Provider, http: httpx.AsyncClient, req: Mapping[str, Any], timeout: float) -> dict:
    try:
        resp = await http.post(p.url, json=_cohere_body(p, req), headers=_openai_headers(p), timeout=timeout)
    except httpx.HTTPError as exc:
        raise _net_error(exc) from exc
    await _raise_for_status(resp)
    try:
        data = resp.json()
        text = "".join(c.get("text", "") for c in data["message"]["content"] if c.get("type", "text") == "text")
    except (ValueError, KeyError, TypeError) as exc:
        raise UpstreamError("malformed response") from exc
    if not text:
        raise UpstreamError("empty response")
    tokens = (data.get("usage") or {}).get("tokens") or {}
    usage = None
    if tokens:
        i, o = int(tokens.get("input_tokens", 0)), int(tokens.get("output_tokens", 0))
        usage = {"prompt_tokens": i, "completion_tokens": o, "total_tokens": i + o}
    return {"choices": [{"index": 0, "message": {"role": "assistant", "content": text},
                         "finish_reason": _COHERE_FINISH.get(data.get("finish_reason"), "stop")}],
            "usage": usage}


# --------------------------------------------------------------------------------------------------
# Dispatch
# --------------------------------------------------------------------------------------------------
_COMPLETE = {"openai": openai_complete, "gemini": gemini_complete, "cohere": cohere_complete}


async def complete(p: Provider, http: httpx.AsyncClient, req: Mapping[str, Any], timeout: float) -> dict:
    return await _COMPLETE[p.spec.kind](p, http, req, timeout)


async def stream(p: Provider, http: httpx.AsyncClient, req: Mapping[str, Any], timeout: float) -> AsyncIterator[dict]:
    if p.spec.kind == "openai":
        async for chunk in openai_stream(p, http, req, timeout):
            yield chunk
        return
    result = await complete(p, http, req, timeout)
    async for chunk in _single_chunk_stream(result):
        yield chunk

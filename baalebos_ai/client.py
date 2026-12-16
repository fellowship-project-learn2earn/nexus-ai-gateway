"""Python SDK for the Baalebos AI gateway: BaalebosAI (sync) and AsyncBaalebosAI (async).

Two wire protocols are spoken:

* ``/v1/chat/completions``: the OpenAI-compatible gateway service, with a ``messages[]`` conversation, a system
  role and SSE streaming. Preferred.
* the legacy ``/webhook/baalebos-ai`` API: one prompt string in, one answer out. The n8n gateway speaks only
  this, and the gateway service still serves it.

``api_style`` (or ``BAALEBOS_API_STYLE``) picks one: ``auto`` (default) tries ``/v1`` and falls back to the legacy
API when the gateway has no ``/v1`` route, remembering that for a day; ``v1`` and ``legacy`` force one.
"""
from __future__ import annotations

import asyncio
import json
import os
import time
from typing import Any, AsyncIterator, Iterable, Iterator, List, Optional, Tuple
from urllib.parse import urlsplit

import httpx
import requests

from . import auth
from .auth import DEFAULT_API_URL
from .exceptions import (
    BaalebosAPIError,
    BaalebosAuthError,
    BaalebosConfigError,
    BaalebosConnectionError,
    BaalebosRateLimitError,
    BaalebosRequestError,
    BaalebosStructuredOutputError,
    BaalebosUnavailableError,
    describe_network_error,
)
from .structured import build_structured_messages, build_structured_prompt, parse_structured_response

_RETRY_STATUSES = (502, 503, 504)
_sleep = time.sleep  # indirection so tests don't actually wait
_async_sleep = asyncio.sleep
_now = time.time

API_STYLES = ("auto", "v1", "legacy")
LEGACY_PATH = "/webhook/baalebos-ai"
ENDPOINT_CACHE_TTL_S = 24 * 3600


# --------------------------------------------------------------------------------------
# Helpers shared by the sync and async clients (no network I/O in here)
# --------------------------------------------------------------------------------------
def derive_url(api_url: str, suffix: str) -> str:
    """'.../webhook/baalebos-ai' + 'signup' -> '.../webhook/baalebos-ai-signup'.
    Lets self-hosted gateways work with no extra configuration."""
    return api_url.rstrip("/") + "-" + suffix


def _resolve_url(api_url: Optional[str]) -> str:
    url = api_url or os.getenv("BAALEBOS_API_URL") or DEFAULT_API_URL
    if not url.startswith(("http://", "https://")):
        raise BaalebosConfigError(f"BAALEBOS_API_URL must start with http:// or https:// (got {url!r}).")
    return url


def _resolve_style(api_style: Optional[str]) -> str:
    style = (api_style or os.getenv("BAALEBOS_API_STYLE") or "auto").strip().lower()
    if style not in API_STYLES:
        raise BaalebosConfigError(f"api_style / BAALEBOS_API_STYLE must be one of {', '.join(API_STYLES)} "
                                  f"(got {style!r}).")
    return style


def split_url(api_url: str) -> Tuple[str, str]:
    """(base, legacy_url) for whichever form of gateway URL was configured.

    'https://gw/webhook/baalebos-ai' -> ('https://gw', 'https://gw/webhook/baalebos-ai')
    'https://gw' or 'https://gw/v1'  -> ('https://gw', 'https://gw/webhook/baalebos-ai')
    /v1/chat/completions lives under base; signup and health stay next to the legacy URL, where both the n8n
    gateway and the gateway service serve them.
    """
    parts = urlsplit(api_url)
    origin = f"{parts.scheme}://{parts.netloc}"
    path = parts.path.rstrip("/")
    if path.endswith("/v1"):
        base = origin + path[: -len("/v1")]
        return base, base + LEGACY_PATH
    if "/webhook/" in path:
        return origin + path[: path.index("/webhook/")], api_url.rstrip("/")
    if path.rsplit("/", 1)[-1] == "baalebos-ai":
        return origin + path[: path.rindex("/")], api_url.rstrip("/")
    return origin + path, origin + path + LEGACY_PATH


def _content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):  # OpenAI content parts
        return "".join(p.get("text", "") for p in content if isinstance(p, dict))
    return "" if content is None else str(content)


def _build_messages(prompt: Optional[str], system: Optional[str], messages: Optional[List[dict]]) -> List[dict]:
    if messages is not None:
        if prompt is not None:
            raise BaalebosConfigError("Pass either a prompt or messages=, not both.")
        if not isinstance(messages, list) or not messages or not all(isinstance(m, dict) for m in messages):
            raise BaalebosConfigError("messages= must be a non-empty list of {'role': ..., 'content': ...} dicts.")
        convo = list(messages)
    elif prompt is None:
        raise BaalebosConfigError("A prompt (or messages=) is required.")
    else:
        convo = [{"role": "user", "content": prompt}]
    if system:
        convo.insert(0, {"role": "system", "content": system})
    return convo


def _flatten(messages: List[dict]) -> str:
    """A conversation as one prompt string, for the legacy API, which has no roles."""
    roles = [m.get("role") for m in messages]
    if roles[-1] == "user" and all(r == "system" for r in roles[:-1]):
        # the common case (instructions + one question): plain text, no transcript labels
        return "\n\n".join(_content_text(m.get("content")).strip() for m in messages)
    return "\n\n".join(f"{str(m.get('role', 'user')).capitalize()}: {_content_text(m.get('content')).strip()}"
                       for m in messages)


def _payload(prompt, mode, temperature, model, models) -> dict:
    """The legacy API's request body."""
    payload: dict = {"message": prompt, "mode": mode}
    if temperature is not None:
        payload["temperature"] = temperature
    if model:
        payload["model"] = model
    if models:
        payload["models"] = models
    return payload


def _v1_payload(messages, temperature, model, models, stream: bool) -> dict:
    """The legacy routing modes, as /v1 sees them: auto (and any unknown mode) is model "auto", an explicit
    `model` pins one provider, and `models` is an ordered fallback list."""
    body: dict = {"model": model or "auto", "messages": messages}
    if models and not model:
        body["models"] = list(models)
    if temperature is not None:
        body["temperature"] = temperature
    if stream:
        body["stream"] = True
    return body


_COMPLETE_OPTIONS = ("tools", "tool_choice", "response_format", "max_tokens", "stop", "top_p", "seed")


def _complete_payload(messages, temperature, model, models, options: dict) -> dict:
    """A /v1 request body with the OpenAI options complete() passes through (tools, tool_choice, ...)."""
    if not isinstance(messages, list) or not messages:
        raise BaalebosConfigError("messages must be a non-empty list of OpenAI chat messages.")
    unknown = sorted(set(options) - set(_COMPLETE_OPTIONS))
    if unknown:
        raise BaalebosConfigError(f"Unsupported option(s) for complete(): {', '.join(unknown)}.")
    body = _v1_payload(list(messages), temperature, model, models, False)
    body.update({k: v for k, v in options.items() if v is not None})
    return body


def _no_v1(base: str) -> BaalebosConfigError:
    return BaalebosConfigError(
        f"complete() needs the OpenAI-compatible /v1 API, and the gateway at {base} serves only the legacy API. "
        "Point BAALEBOS_API_URL at a gateway with /v1, or use chat()."
    )


def _models_url(base: str) -> str:
    return base + "/v1/models"


def _message_from(data, text: str) -> str:
    if isinstance(data, dict):
        err = data.get("error")
        if isinstance(err, dict):  # OpenAI-style error object
            err = err.get("message")
        found = data.get("message") or err
        if found:
            return str(found)
    return (text or "")[:200]


def _is_missing_route(status: int, data) -> bool:
    """True when the gateway has no /v1 route at all (n8n), as opposed to /v1 answering 404 itself
    (e.g. model_not_found), which always carries an OpenAI error object."""
    return status in (404, 405) and not (isinstance(data, dict) and isinstance(data.get("error"), dict))


def _error_code(data) -> Optional[str]:
    err = data.get("error") if isinstance(data, dict) else None
    code = err.get("code") if isinstance(err, dict) else None
    return str(code) if code else None


def _raise_for_status(status: int, message: str, api_url: str, data=None) -> None:
    code = _error_code(data)
    if status == 401:
        raise BaalebosAuthError(
            "The gateway rejected your API key. Unset BAALEBOS_API_KEY to use an auto-registered "
            "key, or check the key you supplied.",
            status_code=401,
        )
    if status == 429:
        raise BaalebosRateLimitError(message or "Daily request limit reached; it resets at 00:00 UTC.", 429, code)
    if status in (400, 413, 422):
        raise BaalebosRequestError(message or f"The gateway rejected the request (HTTP {status}).", status, code)
    if status == 404:
        if isinstance(data, dict) and isinstance(data.get("error"), dict):  # /v1: e.g. an unknown model
            raise BaalebosRequestError(message, 404, code)
        raise BaalebosUnavailableError(
            f"Gateway endpoint not found (HTTP 404) at {api_url}. The service may be down, "
            f"or BAALEBOS_API_URL may be wrong.",
            404,
        )
    if status >= 500:
        raise BaalebosUnavailableError(message or f"The gateway is temporarily unavailable (HTTP {status}).", status,
                                       code)
    raise BaalebosAPIError(f"Unexpected response from the gateway (HTTP {status}): {message}", status, code)


def _extract_text(data) -> str:
    """Understands every shape the gateway has used: text, output, and the nested OpenAI-style
    data.choices[0].message.content."""
    if isinstance(data, dict):
        text = data.get("text") or data.get("output")
        if text:
            return text
        nested = data.get("data")
        choices = nested.get("choices") if isinstance(nested, dict) else None
        if choices:
            try:
                return choices[0]["message"]["content"]
            except (KeyError, IndexError, TypeError):
                pass
    raise BaalebosAPIError("The gateway answered but returned no text.", status_code=200)


def _from_completion(data: dict) -> dict:
    """A /v1 chat.completion in the legacy response shape, so chat_raw() callers see the same keys on both
    APIs. The untouched OpenAI object is under "completion"."""
    choices = data.get("choices") or [{}]
    message = (choices[0] or {}).get("message") or {}
    text = _content_text(message.get("content")) or None
    extra = data.get("x_baalebos") or {}
    out = {"success": True, "text": text, "output": text, "usedModel": data.get("model"),
           "provider": extra.get("provider"), "routingSummary": extra.get("routing"),
           "usage": data.get("usage"), "completion": data}
    if extra.get("warning"):
        out["warning"] = extra["warning"]
    return out


def _sse_text(line) -> Optional[Tuple[bool, List[str]]]:
    """One SSE line -> (done, text pieces), or None for lines that carry nothing (comments, blanks)."""
    if isinstance(line, bytes):
        line = line.decode("utf-8", "replace")
    line = line.strip()
    if not line.startswith("data:"):
        return None
    data = line[len("data:"):].strip()
    if data == "[DONE]":
        return True, []
    try:
        event = json.loads(data)
    except ValueError:
        return None
    if not isinstance(event, dict):
        return None
    if isinstance(event.get("error"), dict):
        raise BaalebosUnavailableError(
            f"The answer stopped part-way: {event['error'].get('message') or 'the provider failed'}", 502)
    pieces = []
    for choice in event.get("choices") or []:
        content = ((choice or {}).get("delta") or {}).get("content")
        if content:
            pieces.append(content)
    return False, pieces


def _iter_sse(lines: Iterable) -> Iterator[str]:
    for line in lines:
        parsed = _sse_text(line)
        if parsed is None:
            continue
        done, pieces = parsed
        yield from pieces
        if done:
            return
    raise BaalebosConnectionError("The stream ended before the answer was complete.")


def _json_or_none(resp):
    try:
        return resp.json()
    except ValueError:
        return None


def _parse_success(resp) -> dict:
    data = _json_or_none(resp)
    if not isinstance(data, dict):
        raise BaalebosUnavailableError("The gateway returned a non-JSON response.", status_code=resp.status_code)
    return data


def _check_json_attempts(max_attempts: int) -> int:
    return max(1, max_attempts)


# ---- remembering which gateways have no /v1 ------------------------------------------------------------
def _endpoint_cache():
    return auth.config_dir() / "endpoints.json"


def _cached_legacy(base: str) -> bool:
    try:
        entry = json.loads(_endpoint_cache().read_text()).get(base) or {}
        return entry.get("style") == "legacy" and _now() - float(entry.get("checked", 0)) < ENDPOINT_CACHE_TTL_S
    except (OSError, ValueError, AttributeError, TypeError):
        return False


def _remember_legacy(base: str) -> None:
    path = _endpoint_cache()
    try:
        try:
            cache = json.loads(path.read_text())
            if not isinstance(cache, dict):
                cache = {}
        except (OSError, ValueError):
            cache = {}
        cache[base] = {"style": "legacy", "checked": _now()}
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(cache))
    except OSError:
        pass  # only an optimisation: the next run probes /v1 again


class _Endpoints:
    """Where to send requests, and which protocol this gateway turned out to speak."""

    def __init__(self, api_url: str, api_style: Optional[str]):
        self.style = _resolve_style(api_style)
        self.base, self.legacy_url = split_url(api_url)
        self.v1_url = self.base + "/v1/chat/completions"
        if self.style == "auto":
            self.active: Optional[str] = "legacy" if _cached_legacy(self.base) else None
        else:
            self.active = self.style

    def use_v1(self, mode: str) -> bool:
        # fanout (every provider answers) has no /v1 equivalent; the legacy API serves it on both backends
        return mode != "fanout" and self.active != "legacy"

    def observe(self, status: int, data) -> bool:
        """Record what a /v1 attempt revealed. True means "no /v1 here: use the legacy API"."""
        if self.style != "auto":
            return False
        if _is_missing_route(status, data):
            self.active = "legacy"
            _remember_legacy(self.base)
            return True
        # a bare 5xx may come from a proxy in front of either backend; an OpenAI error object can only be /v1
        if status < 500 or (isinstance(data, dict) and isinstance(data.get("error"), dict)):
            self.active = "v1"
        return False


# --------------------------------------------------------------------------------------
# Health check (no key needed)
# --------------------------------------------------------------------------------------
def _health_url(api_url: Optional[str]) -> str:
    return derive_url(split_url(_resolve_url(api_url))[1], "health")


def check_status(api_url: Optional[str] = None, timeout: float = 10.0) -> dict:
    """GET the gateway's health endpoint. Needs no API key."""
    return _check_status_with(requests.get, api_url, timeout)


def _check_status_with(get, api_url: Optional[str], timeout: float) -> dict:
    url = _health_url(api_url)
    try:
        resp = get(url, timeout=timeout)
    except requests.RequestException as exc:
        raise BaalebosConnectionError(f"Could not reach the gateway ({url}): {describe_network_error(exc)}") from exc
    if resp.status_code != 200:
        raise BaalebosUnavailableError(f"Health check failed with HTTP {resp.status_code} ({url}).", resp.status_code)
    return _json_or_none(resp) or {"status": "ok"}


# --------------------------------------------------------------------------------------
# Synchronous client
# --------------------------------------------------------------------------------------
class BaalebosAI:
    """
    Synchronous client.

    >>> client = BaalebosAI()            # no key needed: one is registered on first use
    >>> client.chat("explain recursion in one sentence")
    >>> for piece in client.stream("write a haiku", system="you are terse"):
    ...     print(piece, end="")

    Requests share one HTTP connection pool, so later calls skip the TCP and TLS handshake.
    Call close(), or use the client as a context manager, to release it early.
    """

    def __init__(
        self,
        api_url: Optional[str] = None,
        api_key: Optional[str] = None,
        timeout: float = 60.0,
        max_retries: int = 2,
        *,
        api_style: Optional[str] = None,
    ):
        self.api_url = _resolve_url(api_url)
        self.timeout = timeout
        self.max_retries = max_retries
        self._endpoints = _Endpoints(self.api_url, api_style)
        self._api_key = api_key or os.getenv("BAALEBOS_API_KEY") or None
        # A key we registered ourselves can be replaced automatically if the gateway stops
        # recognising it (e.g. after a database rebuild). A key you supplied is never swapped.
        self._managed_key = self._api_key is None
        self._http: Optional[requests.Session] = None

    @property
    def api_style(self) -> str:
        """The protocol in use: "v1", "legacy", or "auto" while it is still undetermined."""
        return self._endpoints.active or "auto"

    @property
    def _session(self) -> requests.Session:
        if self._http is None:
            self._http = requests.Session()
        return self._http

    def close(self) -> None:
        """Release pooled connections. The client opens a new pool if it is used again."""
        if self._http is not None:
            self._http.close()
            self._http = None

    def __enter__(self) -> "BaalebosAI":
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()

    @property
    def api_key(self) -> str:
        if self._api_key is None:
            self._api_key = auth.get_api_key(derive_url(self._endpoints.legacy_url, "signup"))
        return self._api_key

    def _reregister(self) -> None:
        auth.forget_saved_key()
        key = auth.register(derive_url(self._endpoints.legacy_url, "signup"))
        auth.save_key(key)
        self._api_key = key

    def _post(self, url: str, payload: dict, *, v1: bool = False, stream: bool = False) -> requests.Response:
        last_exc: Optional[Exception] = None
        for attempt in range(self.max_retries + 1):
            if attempt:
                _sleep(0.5 * 2 ** (attempt - 1))
            auth_header = {"Authorization": f"Bearer {self.api_key}"} if v1 else {"x-api-key": self.api_key}
            kwargs: dict = {"json": payload, "headers": {"Content-Type": "application/json", **auth_header},
                            "timeout": self.timeout}
            if stream:
                kwargs["stream"] = True
            try:
                resp = self._session.post(url, **kwargs)
            except requests.ConnectionError as exc:  # includes ConnectTimeout: never reached the server
                last_exc = exc
                continue
            except requests.Timeout as exc:
                # The request may have been processed (and counted); don't replay it.
                raise BaalebosConnectionError(f"Request to {url} timed out after {self.timeout:g}s.") from exc
            if resp.status_code in _RETRY_STATUSES and attempt < self.max_retries:
                if stream:
                    resp.close()
                continue
            return resp
        raise BaalebosConnectionError(
            f"Could not reach the gateway at {url}: {describe_network_error(last_exc)}"
        ) from last_exc

    def _send(self, url: str, payload: dict, *, v1: bool, stream: bool = False) -> Optional[requests.Response]:
        """POST with key re-registration. Returns a 200 response, None when auto mode finds no /v1 route,
        or raises the typed error."""
        resp = self._post(url, payload, v1=v1, stream=stream)
        data = _json_or_none(resp) if resp.status_code != 200 else None
        if v1 and self._endpoints.observe(resp.status_code, data):
            return None
        if resp.status_code == 401 and self._managed_key:
            self._reregister()
            resp = self._post(url, payload, v1=v1, stream=stream)
            data = _json_or_none(resp) if resp.status_code != 200 else None
        if resp.status_code != 200:
            _raise_for_status(resp.status_code, _message_from(data, resp.text), url, data)
        return resp

    def _raw(self, messages: List[dict], mode: str, temperature, model, models,
             legacy_prompt: Optional[str] = None) -> dict:
        if self._endpoints.use_v1(mode):
            resp = self._send(self._endpoints.v1_url, _v1_payload(messages, temperature, model, models, False),
                              v1=True)
            if resp is not None:
                return _from_completion(_parse_success(resp))
        prompt = legacy_prompt if legacy_prompt is not None else _flatten(messages)
        resp = self._send(self._endpoints.legacy_url, _payload(prompt, mode, temperature, model, models), v1=False)
        return _parse_success(resp)

    def chat_raw(
        self,
        prompt: Optional[str] = None,
        mode: str = "auto",
        temperature: Optional[float] = 0.7,
        *,
        model: Optional[str] = None,
        models: Optional[List[str]] = None,
        system: Optional[str] = None,
        messages: Optional[List[dict]] = None,
    ) -> dict:
        """The gateway's full response: text, usedModel, provider, routingSummary, ... On /v1 the
        OpenAI chat.completion object is also included, under "completion"."""
        convo = _build_messages(prompt, system, messages)
        legacy = prompt if (messages is None and not system) else None
        return self._raw(convo, mode, temperature, model, models, legacy)

    def chat(
        self,
        prompt: Optional[str] = None,
        mode: str = "auto",
        temperature: Optional[float] = 0.7,
        *,
        model: Optional[str] = None,
        models: Optional[List[str]] = None,
        system: Optional[str] = None,
        messages: Optional[List[dict]] = None,
    ) -> str:
        """Prompt (or a messages= conversation) in, answer text out."""
        return _extract_text(self.chat_raw(prompt, mode, temperature, model=model, models=models,
                                           system=system, messages=messages))

    def stream(
        self,
        prompt: Optional[str] = None,
        mode: str = "auto",
        temperature: Optional[float] = 0.7,
        *,
        model: Optional[str] = None,
        models: Optional[List[str]] = None,
        system: Optional[str] = None,
        messages: Optional[List[dict]] = None,
    ) -> Iterator[str]:
        """Yield the answer in pieces as they arrive. The legacy API cannot stream, so there the whole answer
        arrives as one piece."""
        convo = _build_messages(prompt, system, messages)
        if self._endpoints.use_v1(mode):
            resp = self._send(self._endpoints.v1_url, _v1_payload(convo, temperature, model, models, True),
                              v1=True, stream=True)
            if resp is not None:
                try:
                    yield from _iter_sse(resp.iter_lines())
                except (requests.ConnectionError, requests.exceptions.ChunkedEncodingError) as exc:
                    raise BaalebosConnectionError(
                        f"The connection dropped part-way through the answer: {describe_network_error(exc)}"
                    ) from exc
                finally:
                    resp.close()
                return
        legacy = prompt if (messages is None and not system) else None
        yield _extract_text(self._raw(convo, mode, temperature, model, models, legacy))

    def chat_json(
        self,
        system_prompt: str,
        user_prompt: str,
        required_keys: Optional[List[str]] = None,
        mode: str = "auto",
        max_attempts: int = 2,
        temperature: Optional[float] = 0.2,
    ) -> dict:
        """
        Ask for a JSON object and get a dict back.

        Your instructions go in a system message (folded into the prompt on the legacy API) and the answer is
        parsed leniently. If it still can't be parsed it is asked again, up to max_attempts times in total
        (another provider may answer next time). Raises BaalebosStructuredOutputError if it never yields an
        object with all required_keys.
        """
        convo = build_structured_messages(system_prompt, user_prompt)
        legacy = build_structured_prompt(system_prompt, user_prompt)
        last: Optional[BaalebosStructuredOutputError] = None
        for _ in range(_check_json_attempts(max_attempts)):
            try:
                text = _extract_text(self._raw(convo, mode, temperature, None, None, legacy))
                return parse_structured_response(text, required_keys)
            except BaalebosStructuredOutputError as exc:
                last = exc
        assert last is not None
        raise last

    def complete(
        self,
        messages: List[dict],
        *,
        model: Optional[str] = None,
        models: Optional[List[str]] = None,
        temperature: Optional[float] = None,
        **options: Any,
    ) -> dict:
        """One OpenAI chat completion over /v1, returned untouched (``choices``, ``usage``, ``model``, ...).

        Unlike chat(), this passes OpenAI options through: ``tools``, ``tool_choice``, ``response_format``,
        ``max_tokens``, ``stop``, ``top_p`` and ``seed``. It is what agents build on. It needs /v1 and raises
        BaalebosConfigError on a gateway that serves only the legacy API.
        """
        payload = _complete_payload(messages, temperature, model, models, options)
        if self._endpoints.active == "legacy":
            raise _no_v1(self._endpoints.base)
        resp = self._send(self._endpoints.v1_url, payload, v1=True)
        if resp is None:
            raise _no_v1(self._endpoints.base)
        return _parse_success(resp)

    def list_models(self) -> List[dict]:
        """The models the gateway offers (GET /v1/models, which counts no request against your quota)."""
        url = _models_url(self._endpoints.base)
        try:
            resp = self._session.get(url, headers={"Authorization": f"Bearer {self.api_key}"},
                                     timeout=min(self.timeout, 15.0))
        except requests.RequestException as exc:
            raise BaalebosConnectionError(
                f"Could not reach the gateway ({url}): {describe_network_error(exc)}") from exc
        data = _json_or_none(resp)
        if resp.status_code != 200:
            _raise_for_status(resp.status_code, _message_from(data, resp.text), url, data)
        return list((data or {}).get("data") or [])

    def status(self) -> dict:
        return _check_status_with(self._session.get, self._endpoints.legacy_url, min(self.timeout, 10.0))


# --------------------------------------------------------------------------------------
# Asynchronous client
# --------------------------------------------------------------------------------------
class AsyncBaalebosAI:
    """
    Async client for asyncio codebases (FastAPI, scripts...). Same methods, behaviour and error
    types as BaalebosAI, just awaitable; stream() is an async iterator.

    Note: `api_key` is None until the first request when no key was supplied, because registering
    a key needs the network and a constructor can't await.

    Requests share one httpx.AsyncClient (one connection pool), created on first use in each event
    loop. Call `await aclose()`, or use `async with AsyncBaalebosAI() as client:`, to release it.
    """

    def __init__(
        self,
        api_url: Optional[str] = None,
        api_key: Optional[str] = None,
        timeout: float = 60.0,
        max_retries: int = 2,
        *,
        api_style: Optional[str] = None,
        _transport: Optional[httpx.AsyncBaseTransport] = None,  # tests inject a mock transport
    ):
        self.api_url = _resolve_url(api_url)
        self.timeout = timeout
        self.max_retries = max_retries
        self._endpoints = _Endpoints(self.api_url, api_style)
        self._transport = _transport
        self._api_key = api_key or os.getenv("BAALEBOS_API_KEY") or None
        self._managed_key = self._api_key is None
        self._http: Optional[httpx.AsyncClient] = None
        self._http_loop: Optional[asyncio.AbstractEventLoop] = None

    @property
    def api_style(self) -> str:
        """The protocol in use: "v1", "legacy", or "auto" while it is still undetermined."""
        return self._endpoints.active or "auto"

    def _client(self) -> httpx.AsyncClient:
        # Pooled connections can't cross event loops: a new loop (e.g. a second asyncio.run()) gets a
        # fresh pool. The old one's sockets belong to a loop that has already been closed.
        loop = asyncio.get_running_loop()
        if self._http is None or self._http.is_closed or self._http_loop is not loop:
            self._http = httpx.AsyncClient(timeout=self.timeout, transport=self._transport)
            self._http_loop = loop
        return self._http

    async def aclose(self) -> None:
        """Release pooled connections. The client opens a new pool if it is used again."""
        if self._http is not None:
            http, self._http, self._http_loop = self._http, None, None
            await http.aclose()

    async def __aenter__(self) -> "AsyncBaalebosAI":
        return self

    async def __aexit__(self, *exc_info) -> None:
        await self.aclose()

    @property
    def api_key(self) -> Optional[str]:
        return self._api_key

    async def _ensure_key(self) -> str:
        if self._api_key is None:
            signup = derive_url(self._endpoints.legacy_url, "signup")
            # auth.get_api_key does blocking file and network I/O; keep it off the event loop
            self._api_key = await asyncio.get_running_loop().run_in_executor(None, auth.get_api_key, signup)
        return self._api_key

    async def _reregister(self) -> None:
        signup = derive_url(self._endpoints.legacy_url, "signup")

        def swap() -> str:
            auth.forget_saved_key()
            key = auth.register(signup)
            auth.save_key(key)
            return key

        self._api_key = await asyncio.get_running_loop().run_in_executor(None, swap)

    async def _post(self, url: str, payload: dict, *, v1: bool = False, stream: bool = False) -> httpx.Response:
        last_exc: Optional[Exception] = None
        key = await self._ensure_key()
        http = self._client()
        for attempt in range(self.max_retries + 1):
            if attempt:
                await _async_sleep(0.5 * 2 ** (attempt - 1))
            current = self._api_key or key
            auth_header = {"Authorization": f"Bearer {current}"} if v1 else {"x-api-key": current}
            request = http.build_request("POST", url, json=payload,
                                         headers={"Content-Type": "application/json", **auth_header})
            try:
                resp = await http.send(request, stream=stream)
                if stream and resp.status_code != 200:
                    await resp.aread()  # error bodies are small; read them so .json() works
            except (httpx.ConnectError, httpx.ConnectTimeout) as exc:  # never reached the server
                last_exc = exc
                continue
            except httpx.TimeoutException as exc:
                raise BaalebosConnectionError(f"Request to {url} timed out after {self.timeout:g}s.") from exc
            except httpx.TransportError as exc:
                raise BaalebosConnectionError(
                    f"Could not reach the gateway at {url}: {describe_network_error(exc)}"
                ) from exc
            if resp.status_code in _RETRY_STATUSES and attempt < self.max_retries:
                await resp.aclose()
                continue
            return resp
        raise BaalebosConnectionError(
            f"Could not reach the gateway at {url}: {describe_network_error(last_exc)}"
        ) from last_exc

    async def _send(self, url: str, payload: dict, *, v1: bool, stream: bool = False) -> Optional[httpx.Response]:
        resp = await self._post(url, payload, v1=v1, stream=stream)
        data = _json_or_none(resp) if resp.status_code != 200 else None
        if v1 and self._endpoints.observe(resp.status_code, data):
            return None
        if resp.status_code == 401 and self._managed_key:
            await self._reregister()
            resp = await self._post(url, payload, v1=v1, stream=stream)
            data = _json_or_none(resp) if resp.status_code != 200 else None
        if resp.status_code != 200:
            _raise_for_status(resp.status_code, _message_from(data, resp.text), url, data)
        return resp

    async def _raw(self, messages: List[dict], mode: str, temperature, model, models,
                   legacy_prompt: Optional[str] = None) -> dict:
        if self._endpoints.use_v1(mode):
            resp = await self._send(self._endpoints.v1_url,
                                    _v1_payload(messages, temperature, model, models, False), v1=True)
            if resp is not None:
                return _from_completion(_parse_success(resp))
        prompt = legacy_prompt if legacy_prompt is not None else _flatten(messages)
        resp = await self._send(self._endpoints.legacy_url, _payload(prompt, mode, temperature, model, models),
                                v1=False)
        return _parse_success(resp)

    async def chat_raw(
        self,
        prompt: Optional[str] = None,
        mode: str = "auto",
        temperature: Optional[float] = 0.7,
        *,
        model: Optional[str] = None,
        models: Optional[List[str]] = None,
        system: Optional[str] = None,
        messages: Optional[List[dict]] = None,
    ) -> dict:
        convo = _build_messages(prompt, system, messages)
        legacy = prompt if (messages is None and not system) else None
        return await self._raw(convo, mode, temperature, model, models, legacy)

    async def chat(
        self,
        prompt: Optional[str] = None,
        mode: str = "auto",
        temperature: Optional[float] = 0.7,
        *,
        model: Optional[str] = None,
        models: Optional[List[str]] = None,
        system: Optional[str] = None,
        messages: Optional[List[dict]] = None,
    ) -> str:
        return _extract_text(await self.chat_raw(prompt, mode, temperature, model=model, models=models,
                                                 system=system, messages=messages))

    async def stream(
        self,
        prompt: Optional[str] = None,
        mode: str = "auto",
        temperature: Optional[float] = 0.7,
        *,
        model: Optional[str] = None,
        models: Optional[List[str]] = None,
        system: Optional[str] = None,
        messages: Optional[List[dict]] = None,
    ) -> AsyncIterator[str]:
        """Async-iterate the answer in pieces as they arrive (one piece on the legacy API)."""
        convo = _build_messages(prompt, system, messages)
        if self._endpoints.use_v1(mode):
            resp = await self._send(self._endpoints.v1_url, _v1_payload(convo, temperature, model, models, True),
                                    v1=True, stream=True)
            if resp is not None:
                try:
                    done = False
                    async for line in resp.aiter_lines():
                        parsed = _sse_text(line)
                        if parsed is None:
                            continue
                        done, pieces = parsed
                        for piece in pieces:
                            yield piece
                        if done:
                            break
                    if not done:
                        raise BaalebosConnectionError("The stream ended before the answer was complete.")
                except httpx.TransportError as exc:
                    raise BaalebosConnectionError(
                        f"The connection dropped part-way through the answer: {describe_network_error(exc)}"
                    ) from exc
                finally:
                    await resp.aclose()
                return
        legacy = prompt if (messages is None and not system) else None
        yield _extract_text(await self._raw(convo, mode, temperature, model, models, legacy))

    async def chat_json(
        self,
        system_prompt: str,
        user_prompt: str,
        required_keys: Optional[List[str]] = None,
        mode: str = "auto",
        max_attempts: int = 2,
        temperature: Optional[float] = 0.2,
    ) -> dict:
        convo = build_structured_messages(system_prompt, user_prompt)
        legacy = build_structured_prompt(system_prompt, user_prompt)
        last: Optional[BaalebosStructuredOutputError] = None
        for _ in range(_check_json_attempts(max_attempts)):
            try:
                text = _extract_text(await self._raw(convo, mode, temperature, None, None, legacy))
                return parse_structured_response(text, required_keys)
            except BaalebosStructuredOutputError as exc:
                last = exc
        assert last is not None
        raise last

    async def complete(
        self,
        messages: List[dict],
        *,
        model: Optional[str] = None,
        models: Optional[List[str]] = None,
        temperature: Optional[float] = None,
        **options: Any,
    ) -> dict:
        """Async BaalebosAI.complete(): one raw OpenAI chat completion over /v1, with tools and other options."""
        payload = _complete_payload(messages, temperature, model, models, options)
        if self._endpoints.active == "legacy":
            raise _no_v1(self._endpoints.base)
        resp = await self._send(self._endpoints.v1_url, payload, v1=True)
        if resp is None:
            raise _no_v1(self._endpoints.base)
        return _parse_success(resp)

    async def list_models(self) -> List[dict]:
        """The models the gateway offers (GET /v1/models; counts no request)."""
        key = await self._ensure_key()
        url = _models_url(self._endpoints.base)
        try:
            resp = await self._client().get(url, headers={"Authorization": f"Bearer {key}"},
                                            timeout=min(self.timeout, 15.0))
        except httpx.HTTPError as exc:
            raise BaalebosConnectionError(
                f"Could not reach the gateway ({url}): {describe_network_error(exc)}") from exc
        data = _json_or_none(resp)
        if resp.status_code != 200:
            _raise_for_status(resp.status_code, _message_from(data, resp.text), url, data)
        return list((data or {}).get("data") or [])

    async def status(self) -> dict:
        url = _health_url(self._endpoints.legacy_url)
        try:
            resp = await self._client().get(url, timeout=min(self.timeout, 10.0))
        except httpx.HTTPError as exc:
            raise BaalebosConnectionError(
                f"Could not reach the gateway ({url}): {describe_network_error(exc)}"
            ) from exc
        if resp.status_code != 200:
            raise BaalebosUnavailableError(
                f"Health check failed with HTTP {resp.status_code} ({url}).", resp.status_code
            )
        return _json_or_none(resp) or {"status": "ok"}

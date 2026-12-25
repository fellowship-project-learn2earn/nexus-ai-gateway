"""Where the CLI and the agent send a conversation: the Baalebos gateway, or (through a profile) any
OpenAI-compatible endpoint such as your own Groq key or a local Ollama, with an optional fallback chain.

Every backend has the same three calls, all taking OpenAI chat messages:

* ``stream(messages)`` yields text pieces;
* ``chat(messages)`` returns the whole answer;
* ``complete(messages, tools=...)`` returns the raw OpenAI completion (tool calls included).

Keys for direct endpoints come from the environment variable a profile names (``api_key_env``); they are never
written to the config file.
"""
from __future__ import annotations

import email.utils
import os
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterator, List, Optional

import requests

from .client import BaalebosAI, _iter_sse, _json_or_none, _message_from, _raise_for_status
from .config import Config
from .exceptions import (
    BaalebosConfigError,
    BaalebosConnectionError,
    BaalebosRateLimitError,
    BaalebosUnavailableError,
    describe_network_error,
)

__all__ = ["Backend", "DirectBackend", "FallbackBackend", "GatewayBackend", "Options", "active_profile",
           "build_backend", "text_of"]

_RETRY_STATUSES = (502, 503, 504)
# "Please try again in 7.98s", "in 802.5ms", "in 1m2.5s": providers put the wait in the message as well
_TRY_AGAIN = re.compile(r"try again in\s+(?:(\d+)m)?\s*(?:(\d+(?:\.\d+)?)(ms|s))?", re.I)


def retry_after(headers: Any, message: str) -> Optional[float]:
    """Seconds the provider asks us to wait: its Retry-After header (seconds or an HTTP date), else a
    "try again in ..." phrase in the error message. None when it says nothing."""
    value = (headers or {}).get("Retry-After") if hasattr(headers, "get") else None
    if value:
        try:
            return max(0.0, float(value))
        except ValueError:
            when = email.utils.parsedate_to_datetime(value) if value else None
            if when is not None:
                return max(0.0, when.timestamp() - time.time())
    match = _TRY_AGAIN.search(message or "")
    if match and (match.group(1) or match.group(2)):
        seconds = float(match.group(1) or 0) * 60
        if match.group(2):
            seconds += float(match.group(2)) / (1000 if match.group(3).lower() == "ms" else 1)
        return seconds
    return None
_sleep = time.sleep  # indirection so tests don't wait

# errors that mean "this backend can't serve you right now; another one might"
SWITCHABLE = (BaalebosRateLimitError, BaalebosUnavailableError, BaalebosConnectionError)


def text_of(completion: Dict[str, Any]) -> str:
    try:
        content = completion["choices"][0]["message"].get("content")
    except (KeyError, IndexError, TypeError, AttributeError):
        return ""
    if isinstance(content, list):
        return "".join(p.get("text", "") for p in content if isinstance(p, dict))
    return content or ""


@dataclass
class Options:
    """Generation settings after flags, environment, profile and [defaults] are merged."""
    model: Optional[str] = None
    models: List[str] = field(default_factory=list)
    model_flag: Optional[str] = None   # --model as typed; overrides the model of the profile named with -p
    mode: str = "auto"
    temperature: Optional[float] = 0.7
    system: str = ""
    render: str = "auto"
    api: Optional[str] = None


class Backend:
    name = "backend"

    def stream(self, messages: List[dict]) -> Iterator[str]:
        raise NotImplementedError

    def chat(self, messages: List[dict]) -> str:
        return "".join(self.stream(messages))

    def complete(self, messages: List[dict], **options: Any) -> Dict[str, Any]:
        raise NotImplementedError

    def close(self) -> None:
        pass


class GatewayBackend(Backend):
    def __init__(self, opts: Options, client: Optional[BaalebosAI] = None, name: str = "gateway"):
        self.opts = opts
        self.client = client or BaalebosAI(api_style=opts.api)
        self.name = name

    def _model(self) -> Optional[str]:
        return None if self.opts.model in (None, "", "auto") else self.opts.model

    def stream(self, messages: List[dict]) -> Iterator[str]:
        return self.client.stream(mode=self.opts.mode, temperature=self.opts.temperature, model=self._model(),
                                  models=self.opts.models or None, messages=messages)

    def chat(self, messages: List[dict]) -> str:
        return self.client.chat(mode=self.opts.mode, temperature=self.opts.temperature, model=self._model(),
                                models=self.opts.models or None, messages=messages)

    def complete(self, messages: List[dict], **options: Any) -> Dict[str, Any]:
        model = options.pop("model", None) or self._model()
        models = options.pop("models", None) or (self.opts.models or None)
        temperature = options.pop("temperature", self.opts.temperature)
        return self.client.complete(messages, model=model, models=models, temperature=temperature, **options)

    def close(self) -> None:
        self.client.close()


class DirectBackend(Backend):
    """Any OpenAI-compatible /chat/completions endpoint, called directly (no gateway, no quota of ours)."""

    def __init__(self, name: str, base_url: str, model: str, api_key_env: Any = None,
                 temperature: Optional[float] = 0.7, timeout: float = 120.0, max_retries: int = 2):
        if not model:
            raise BaalebosConfigError(f"Profile '{name}' points at {base_url} and needs a model "
                                      f"(`ai config set profiles.{name}.model <model>`).")
        self.name = name
        self.url = base_url.rstrip("/") + "/chat/completions"
        self.model = model
        # one variable name, or several (the first that is set wins)
        self.key_envs: List[str] = [api_key_env] if isinstance(api_key_env, str) else list(api_key_env or [])
        self.temperature = temperature
        self.timeout = timeout
        self.max_retries = max_retries
        self._http = requests.Session()

    def _headers(self) -> Dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.key_envs:
            key = next((os.getenv(e) for e in self.key_envs if os.getenv(e)), None)
            if not key:
                names = " or ".join(f"${e}" for e in self.key_envs)
                raise BaalebosConfigError(f"Profile '{self.name}' reads its key from {names}, which is not set.")
            headers["Authorization"] = f"Bearer {key}"
        return headers

    def _post(self, body: dict, stream: bool = False) -> requests.Response:
        body = {"model": self.model, **body}
        if self.temperature is not None and "temperature" not in body:
            body["temperature"] = self.temperature
        headers = self._headers()
        for attempt in range(self.max_retries + 1):
            if attempt:
                _sleep(0.5 * 2 ** (attempt - 1))
            try:
                resp = self._http.post(self.url, json=body, headers=headers, timeout=self.timeout, stream=stream)
            except requests.Timeout as exc:  # never replayed: the request may have been served (and billed)
                raise BaalebosConnectionError(f"{self.url} timed out: {describe_network_error(exc)}") from exc
            except requests.RequestException as exc:
                if attempt < self.max_retries:
                    continue
                raise BaalebosConnectionError(f"Could not reach {self.url}: {describe_network_error(exc)}") from exc
            if resp.status_code in _RETRY_STATUSES and attempt < self.max_retries:
                resp.close()
                continue
            break
        if resp.status_code != 200:
            data = _json_or_none(resp)
            message = _message_from(data, resp.text)
            try:
                _raise_for_status(resp.status_code, message, self.url, data)
            except SWITCHABLE as exc:
                exc.retry_after = retry_after(getattr(resp, "headers", None), message)  # type: ignore[attr-defined]
                raise
        return resp

    def stream(self, messages: List[dict]) -> Iterator[str]:
        resp = self._post({"messages": messages, "stream": True}, stream=True)
        try:
            yield from _iter_sse(resp.iter_lines())
        finally:
            resp.close()

    def chat(self, messages: List[dict]) -> str:
        return text_of(self.complete(messages))

    def complete(self, messages: List[dict], **options: Any) -> Dict[str, Any]:
        options.pop("models", None)
        if options.get("model") in (None, "", "auto"):
            options.pop("model", None)
        data = _json_or_none(self._post({"messages": messages, **{k: v for k, v in options.items() if v is not None}}))
        if not isinstance(data, dict):
            raise BaalebosUnavailableError(f"{self.url} returned a non-JSON response.", 200)
        return data

    def list_models(self) -> List[dict]:
        url = self.url[: -len("/chat/completions")] + "/models"
        try:
            resp = self._http.get(url, headers=self._headers(), timeout=min(self.timeout, 15.0))
        except requests.RequestException as exc:
            raise BaalebosConnectionError(f"Could not reach {url}: {describe_network_error(exc)}") from exc
        data = _json_or_none(resp)
        if resp.status_code != 200:
            _raise_for_status(resp.status_code, _message_from(data, resp.text), url, data)
        return list((data or {}).get("data") or [])

    def close(self) -> None:
        self._http.close()


class FallbackBackend(Backend):
    """Try each backend in turn; move on when one is rate-limited, down or unreachable. A stream switches only
    before its first piece, so an answer is never stitched together from two models."""

    def __init__(self, backends: List[Backend], on_switch: Optional[Callable[[Backend, Backend, Exception], None]]
                 = None):
        if not backends:
            raise BaalebosConfigError("No backend configured.")
        self.backends = backends
        self.on_switch = on_switch
        self.name = backends[0].name

    def _each(self, call: Callable[[Backend], Any]) -> Any:
        last: Optional[Exception] = None
        for i, backend in enumerate(self.backends):
            try:
                return call(backend)
            except SWITCHABLE as exc:
                last = exc
                if i + 1 < len(self.backends) and self.on_switch:
                    self.on_switch(backend, self.backends[i + 1], exc)
        assert last is not None
        raise last

    def stream(self, messages: List[dict]) -> Iterator[str]:
        last: Optional[Exception] = None
        for i, backend in enumerate(self.backends):
            pieces = iter(backend.stream(messages))
            try:
                first = next(pieces, None)
            except SWITCHABLE as exc:
                last = exc
                if i + 1 < len(self.backends) and self.on_switch:
                    self.on_switch(backend, self.backends[i + 1], exc)
                continue
            self.name = backend.name
            if first is not None:
                yield first
            yield from pieces
            return
        assert last is not None
        raise last

    def chat(self, messages: List[dict]) -> str:
        return self._each(lambda b: b.chat(messages))

    def complete(self, messages: List[dict], **options: Any) -> Dict[str, Any]:
        return self._each(lambda b: b.complete(messages, **dict(options)))

    def close(self) -> None:
        for b in self.backends:
            b.close()


def active_profile(cfg: Config, flag: Optional[str] = None) -> Optional[str]:
    """The profile in effect: -p, then $BAALEBOS_PROFILE, then defaults.profile. None (or "gateway") means the
    shared gateway."""
    name = flag or os.getenv("BAALEBOS_PROFILE") or cfg.default("profile") or None
    return None if name in (None, "", "gateway") else name


def _single(cfg: Config, name: str, profile: Dict[str, Any], opts: Options,
            model_flag: Optional[str] = None) -> Backend:
    """One profile as one backend (its own `fallback`/`chain` are not followed here). `model_flag` (--model)
    replaces the profile's and preset's model."""
    from .providers import PROVIDERS

    preset = PROVIDERS.get(str(profile.get("provider") or ""))
    if profile.get("provider") and preset is None:
        raise BaalebosConfigError(f"Profile '{name}': unknown provider '{profile['provider']}' "
                                  f"(built in: {', '.join(PROVIDERS)}).")
    base_url = profile.get("base_url") or (preset.base_url if preset else None)
    if base_url:
        model = model_flag or profile.get("model") or (preset.model if preset else None) or opts.model or ""
        if model == "auto" and preset:
            model = preset.model
        key_env = profile.get("api_key_env") or (preset.key_env if preset else None)
        return DirectBackend(name, str(base_url), str(model), key_env, profile.get("temperature", opts.temperature))
    return GatewayBackend(opts, name=name)


def build_backend(cfg: Config, opts: Options, profile_name: Optional[str] = None,
                  on_switch: Optional[Callable[[Backend, Backend, Exception], None]] = None) -> Backend:
    """The backend for these options: the gateway; a profile (or built-in provider) followed by its `fallback`
    chain; or a profile with `chain = [...]`, which tries each named profile in turn."""
    if not profile_name or profile_name == "gateway":
        return GatewayBackend(opts)
    first = cfg.profile(profile_name)
    if first.get("chain"):
        names = [str(n) for n in first["chain"]]
        if profile_name in names:
            raise BaalebosConfigError(f"Profile '{profile_name}' lists itself in its chain.")
        chain = [GatewayBackend(opts, name="gateway") if n == "gateway" else _single(cfg, n, cfg.profile(n), opts)
                 for n in names]
        return chain[0] if len(chain) == 1 else FallbackBackend(chain, on_switch)
    chain: List[Backend] = []
    seen = set()
    name: Optional[str] = profile_name
    while name:
        if name in seen:
            raise BaalebosConfigError(f"Profile fallback loop at '{name}'.")
        seen.add(name)
        if name == "gateway":  # the built-in name for the shared gateway with the current options
            chain.append(GatewayBackend(opts, name="gateway"))
            break
        profile = cfg.profile(name)
        # --model applies to the profile you named, not to the fallbacks behind it (other providers)
        chain.append(_single(cfg, name, profile, opts, opts.model_flag if name == profile_name else None))
        name = profile.get("fallback")
    return chain[0] if len(chain) == 1 else FallbackBackend(chain, on_switch)

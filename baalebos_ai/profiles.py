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

import os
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

__all__ = ["Backend", "DirectBackend", "FallbackBackend", "GatewayBackend", "Options", "build_backend",
           "text_of"]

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

    def __init__(self, name: str, base_url: str, model: str, api_key_env: Optional[str] = None,
                 temperature: Optional[float] = 0.7, timeout: float = 120.0):
        if not model:
            raise BaalebosConfigError(f"Profile '{name}' points at {base_url} and needs a model "
                                      f"(`ai config set profiles.{name}.model <model>`).")
        self.name = name
        self.url = base_url.rstrip("/") + "/chat/completions"
        self.model = model
        self.key_env = api_key_env
        self.temperature = temperature
        self.timeout = timeout
        self._http = requests.Session()

    def _headers(self) -> Dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.key_env:
            key = os.getenv(self.key_env)
            if not key:
                raise BaalebosConfigError(
                    f"Profile '{self.name}' reads its key from ${self.key_env}, which is not set.")
            headers["Authorization"] = f"Bearer {key}"
        return headers

    def _post(self, body: dict, stream: bool = False) -> requests.Response:
        body = {"model": self.model, **body}
        if self.temperature is not None and "temperature" not in body:
            body["temperature"] = self.temperature
        try:
            resp = self._http.post(self.url, json=body, headers=self._headers(), timeout=self.timeout, stream=stream)
        except requests.RequestException as exc:
            raise BaalebosConnectionError(f"Could not reach {self.url}: {describe_network_error(exc)}") from exc
        if resp.status_code != 200:
            data = _json_or_none(resp)
            _raise_for_status(resp.status_code, _message_from(data, resp.text), self.url, data)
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


def _profile_backend(cfg: Config, name: str, profile: Dict[str, Any], opts: Options) -> Backend:
    if profile.get("base_url"):
        return DirectBackend(name, str(profile["base_url"]), str(profile.get("model") or opts.model or ""),
                             profile.get("api_key_env"), profile.get("temperature", opts.temperature))
    return GatewayBackend(opts, name=name)


def build_backend(cfg: Config, opts: Options, profile_name: Optional[str] = None,
                  on_switch: Optional[Callable[[Backend, Backend, Exception], None]] = None) -> Backend:
    """The backend for these options: the gateway, or the named profile followed by its `fallback` chain."""
    if not profile_name:
        return GatewayBackend(opts)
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
        chain.append(_profile_backend(cfg, name, profile, opts))
        name = profile.get("fallback")
    return chain[0] if len(chain) == 1 else FallbackBackend(chain, on_switch)

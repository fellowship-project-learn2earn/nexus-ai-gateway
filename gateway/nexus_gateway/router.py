"""Chooses providers for a request and fails over between them.

`model` in the request selects the route:
- "auto" (or omitted): every configured provider that can serve the request, in pool order.
- a provider id (see GET /v1/models): only that provider.
- the extension field `models: [...]` (with model "auto"): those providers, in that order.

Providers that can't serve the request (tools or JSON mode they don't support, or a context window too small
for the prompt plus max_tokens) or whose circuit is open are skipped. Streaming fails over only until the first
chunk arrives; after that the client has text, so a mid-stream failure ends the stream with an error event
instead of silently restarting on another model.
"""
from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Dict, List, Mapping, Optional, Sequence

import httpx

from . import providers as prov
from .breaker import Breaker
from .errors import APIError, UpstreamError

AUTO_MODELS = ("auto", "baalebos-auto")


@dataclass
class Attempt:
    provider: str
    model: str
    ok: bool
    status: Optional[int] = None
    error: Optional[str] = None  # internal detail: shown to admins with debug only

    def public(self, debug: bool) -> dict:
        out: Dict[str, Any] = {"provider": self.provider, "model": self.model, "ok": self.ok}
        if not self.ok and self.status is not None:
            out["status"] = self.status
        if debug and self.error:
            out["error"] = self.error
        return out


@dataclass
class Routed:
    provider: prov.Provider
    attempts: List[Attempt] = field(default_factory=list)


def needs_tools(req: Mapping[str, Any]) -> bool:
    if req.get("tools"):
        return True
    return any(m.get("role") == "tool" or m.get("tool_calls") for m in req["messages"])


def needs_json(req: Mapping[str, Any]) -> bool:
    rf = req.get("response_format")
    return isinstance(rf, dict) and rf.get("type") in ("json_object", "json_schema")


class Router:
    def __init__(self, providers: Sequence[prov.Provider], breaker: Breaker, http: httpx.AsyncClient,
                 provider_timeout_s: float, deadline_s: float, clock=time.monotonic):
        self.providers = list(providers)
        self.by_id = {p.id: p for p in self.providers}
        self.breaker = breaker
        self.http = http
        self.provider_timeout_s = provider_timeout_s
        self.deadline_s = deadline_s
        self.clock = clock

    # ---- selection ---------------------------------------------------------------------------------
    def _lookup(self, model_id: str) -> prov.Provider:
        pid = prov.ALIASES.get(model_id, model_id)
        p = self.by_id.get(pid)
        if p is not None:
            return p
        if any(s.id == pid for s in prov.SPECS):
            raise APIError(503, "model_not_configured", f"model '{model_id}' is not configured on this gateway")
        valid = ", ".join(["auto", *self.by_id])
        raise APIError(404, "model_not_found", f"model '{model_id}' does not exist; available: {valid}")

    def select(self, req: Mapping[str, Any]) -> List[prov.Provider]:
        model = req.get("model") or "auto"
        if not isinstance(model, str):
            raise APIError(400, "invalid_model", "model must be a string")
        explicit = model not in AUTO_MODELS
        listed = req.get("models")
        if explicit:
            chain = [self._lookup(model)]
        elif listed is not None:
            if not isinstance(listed, list) or not listed or not all(isinstance(m, str) for m in listed):
                raise APIError(400, "invalid_models", "models must be a non-empty list of model ids")
            chain = [self._lookup(m) for m in dict.fromkeys(listed)]
        else:
            chain = list(self.providers)
            if not chain:
                raise APIError(503, "no_providers", "no providers are configured on this gateway")

        which = f"model '{model}'" if explicit else "none of the selected models"
        tools, json_mode = needs_tools(req), needs_json(req)
        capable = [p for p in chain if (not tools or p.supports_tools) and (not json_mode or p.supports_json)]
        if not capable:
            need = "tool calling" if tools else "JSON mode"
            raise APIError(400, "unsupported_feature", f"{which} supports {need}")
        needed = prov.estimate_tokens(req) + (req["max_tokens"] if isinstance(req.get("max_tokens"), int) else 0)
        capable = [p for p in capable if needed <= p.context_tokens]
        if not capable:
            raise APIError(400, "context_length_exceeded",
                           f"the request needs about {needed} tokens; {which} has a large enough context window")

        ready = [p for p in capable if self.breaker.available(p.id)]
        if not ready:
            wait = min(self.breaker.retry_in(p.id) for p in capable)
            raise APIError(503, "providers_cooling_down",
                           "every selected provider is rate-limited or failing; retry shortly",
                           headers={"Retry-After": str(max(1, int(wait + 0.999)))})
        return ready

    # ---- execution ---------------------------------------------------------------------------------
    def _budget(self, started: float) -> Optional[float]:
        remaining = self.deadline_s - (self.clock() - started)
        if remaining <= 0:
            return None
        return min(self.provider_timeout_s, remaining)

    def _fail(self, p: prov.Provider, err: UpstreamError, attempts: List[Attempt]) -> None:
        self.breaker.record_failure(p.id, err)
        attempts.append(Attempt(p.name, p.id, False, err.status, str(err)))

    @staticmethod
    def _exhausted(attempts: List[Attempt]) -> APIError:
        err = APIError(502, "all_providers_failed", "every provider failed or is unavailable; try again shortly")
        err.attempts = attempts  # type: ignore[attr-defined]
        return err

    async def complete(self, req: Mapping[str, Any]) -> tuple[Routed, dict]:
        started = self.clock()
        attempts: List[Attempt] = []
        for p in self.select(req):
            timeout = self._budget(started)
            if timeout is None:
                break
            t0 = self.clock()
            try:
                result = await prov.complete(p, self.http, req, timeout)
            except UpstreamError as err:
                self._fail(p, err, attempts)
                continue
            self.breaker.record_success(p.id, self.clock() - t0)
            attempts.append(Attempt(p.name, p.id, True))
            return Routed(p, attempts), result
        raise self._exhausted(attempts)

    async def fanout(self, req: Mapping[str, Any]) -> List[tuple[prov.Provider, Optional[dict], Attempt]]:
        """Ask every selected provider in parallel (the legacy API's `fanout` mode)."""
        timeout = self._budget(self.clock()) or self.provider_timeout_s

        async def one(p: prov.Provider):
            t0 = self.clock()
            try:
                result = await prov.complete(p, self.http, req, timeout)
            except UpstreamError as err:
                self.breaker.record_failure(p.id, err)
                return p, None, Attempt(p.name, p.id, False, err.status, str(err))
            self.breaker.record_success(p.id, self.clock() - t0)
            return p, result, Attempt(p.name, p.id, True)

        return list(await asyncio.gather(*(one(p) for p in self.select(req))))

    async def stream(self, req: Mapping[str, Any]) -> tuple[Routed, AsyncIterator[dict]]:
        """Returns once a provider has produced its first chunk. The iterator yields that chunk first."""
        started = self.clock()
        attempts: List[Attempt] = []
        for p in self.select(req):
            timeout = self._budget(started)
            if timeout is None:
                break
            t0 = self.clock()
            agen = prov.stream(p, self.http, req, timeout)
            try:
                first = await agen.__anext__()
            except StopAsyncIteration:
                self._fail(p, UpstreamError("empty stream"), attempts)
                continue
            except UpstreamError as err:
                await agen.aclose()
                self._fail(p, err, attempts)
                continue
            routed = Routed(p, attempts)
            return routed, self._continue(routed, first, agen, t0)
        raise self._exhausted(attempts)

    async def _continue(self, routed: Routed, first: dict, agen: AsyncIterator[dict],
                        t0: float) -> AsyncIterator[dict]:
        p = routed.provider
        try:
            yield first
            async for chunk in agen:
                yield chunk
        except UpstreamError as err:
            self._fail(p, err, routed.attempts)
            raise
        finally:
            await agen.aclose()  # type: ignore[attr-defined]
        self.breaker.record_success(p.id, self.clock() - t0)
        routed.attempts.append(Attempt(p.name, p.id, True))

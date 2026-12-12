"""The n8n gateway's API, served by this service, so SDK 1.x and the `ai` CLI can switch with a URL change.

POST /baalebos-ai          {message, mode, model, models, temperature, debug} -> {success, text, output, ...}
POST /baalebos-ai-signup   -> {api_key}
GET  /baalebos-ai-health   -> {status, service}

Each is also served under /webhook/ (the n8n paths), so pointing the existing public hostname at this service
is enough: no client needs a new URL. Error bodies keep the n8n shape ({"error": code, "message": text}) that
the SDK parses. Routing, failover, circuit breaking and quotas are the same as /v1.
"""
from __future__ import annotations

import math
from typing import Any, List, Mapping

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from .config import Settings
from .errors import APIError
from .router import Attempt, Router

MODES = ("auto", "manual", "fanout", "fallback")
UNAVAILABLE = {"error": "service_unavailable", "message": "key service temporarily unavailable, please retry shortly"}
SENSITIVE = ("ssn", "bvn", "nin", "password", "passport", "salary", "medical", "diagnosis", "bank account",
             "credit card")

# /v1 error codes -> the codes the n8n gateway used for the same situations
_LEGACY_CODES = {401: "unauthorized", 429: "rate_limited"}
_LEGACY_MESSAGES = {
    401: "missing or invalid x-api-key header",
    429: "daily request limit reached; it resets at 00:00 UTC",
}


def _error(status: int, code: str, message: str, **extra: Any) -> JSONResponse:
    return JSONResponse({"error": code, "message": message, "statusCode": status, **extra}, status_code=status)


def _from_api_error(exc: APIError, router: Router) -> JSONResponse:
    if exc.code == "key_service_unavailable":
        return JSONResponse({**UNAVAILABLE, "statusCode": 503}, status_code=503)
    if exc.code == "model_not_found":
        valid = ", ".join(p.id for p in router.providers)
        return _error(400, "unknown_model", f"{exc.message.split(';')[0]}; valid ids: {valid}")
    status = exc.status
    response = _error(status, _LEGACY_CODES.get(status, exc.code), _LEGACY_MESSAGES.get(status, exc.message))
    response.headers.update(exc.headers)
    return response


def client_ip(request: Request) -> str:
    """Same order as n8n/client_ip.js: Cloudflare, x-real-ip, last x-forwarded-for entry; then the socket peer.
    These headers are only trustworthy behind the Cloudflare Tunnel: don't expose this port directly."""
    h = request.headers
    first = (h.get("cf-connecting-ip") or "").split(",")[0].strip()
    real = (h.get("x-real-ip") or "").split(",")[0].strip()
    forwarded = (h.get("x-forwarded-for") or "").split(",")[-1].strip()
    peer = request.client.host if request.client else ""
    return first or real or forwarded or peer or "unknown"


def _summary(attempts: List[Attempt], debug: bool, texts: Mapping[str, str] | None = None) -> List[dict]:
    out = []
    for a in attempts:
        item: dict = {"provider": a.provider, "model": a.model, "ok": a.ok}
        if texts and a.ok and a.model in texts:
            item["text"] = texts[a.model]
        if debug and not a.ok and a.error:
            item["error"] = a.error
        out.append(item)
    return out


def register(app: FastAPI, settings: Settings) -> None:
    async def chat(request: Request) -> JSONResponse:
        router: Router = request.app.state.router
        try:
            principal = await request.app.state.auth.authorize(request.headers)
        except APIError as exc:
            return _from_api_error(exc, router)
        try:
            body = await request.json()
        except ValueError:
            body = None
        if not isinstance(body, dict):
            body = {}
        message = body.get("message")
        if not isinstance(message, str) or not message.strip():
            return _error(400, "bad_request", "message (non-empty string) is required")
        if len(message) > settings.max_input_chars:
            return _error(413, "message_too_long", f"message must be at most {settings.max_input_chars} characters")
        mode = str(body.get("mode") or "auto").lower()
        mode = mode if mode in MODES else "auto"
        debug = principal.is_master and body.get("debug") is True

        req: dict = {"messages": [{"role": "user", "content": message}], "model": "auto"}
        t = body.get("temperature")
        if isinstance(t, (int, float)) and not isinstance(t, bool) and math.isfinite(t):
            req["temperature"] = min(max(float(t), 0.0), 1.0)
        models = body.get("models")
        has_models = isinstance(models, list) and models and all(isinstance(m, str) for m in models)
        if mode == "manual":
            model = body.get("model")
            if not isinstance(model, str) or not model:
                valid = ", ".join(p.id for p in router.providers)
                return _error(400, "unknown_model", f"model is required in manual mode; valid ids: {valid}")
            req["model"] = model
        elif mode in ("fanout", "fallback") and has_models:
            req["models"] = models

        lower = message.lower()
        classification = "sensitive" if any(w in lower for w in SENSITIVE) else "general"
        result: dict = {"classification": classification, "mode": mode}
        if classification == "sensitive":
            result["warning"] = "message looks sensitive; it was sent to third-party free-tier providers"

        try:
            if mode == "fanout":
                outcomes = await router.fanout(req)
                attempts = [a for _, _, a in outcomes]
                texts = {p.id: r["choices"][0]["message"].get("content") or "" for p, r, a in outcomes if a.ok}
                winner = next(((p, r) for p, r, a in outcomes if a.ok), None)
                summary = _summary(attempts, debug, texts)
            else:
                routed, res = await router.complete(req)
                winner = (routed.provider, res)
                summary = _summary(routed.attempts, debug)
        except APIError as exc:
            attempts = getattr(exc, "attempts", None)
            if attempts is None:
                return _from_api_error(exc, router)
            winner, summary = None, _summary(attempts, debug)

        if winner is None:
            return JSONResponse({"success": False, "text": None, "output": None, "usedModel": None, "provider": None,
                                 **result, "routingSummary": summary, "statusCode": 502,
                                 "error": "all_providers_failed",
                                 "message": "every provider failed or is unconfigured; try again shortly"},
                                status_code=502)
        provider, res = winner
        text = res["choices"][0]["message"].get("content") or ""
        return JSONResponse({"success": True, "text": text, "output": text, "usedModel": provider.id,
                             "provider": provider.name, **result, "routingSummary": summary, "statusCode": 200})

    async def signup(request: Request) -> JSONResponse:
        store = request.app.state.auth.quota
        if store is None:
            return JSONResponse(UNAVAILABLE, status_code=503)
        try:
            key = await store.create_key(client_ip(request), settings.signups_per_ip_per_day, settings.ip_hash_salt)
        except Exception:
            return JSONResponse(UNAVAILABLE, status_code=503)
        if not key:
            return JSONResponse({"error": "too_many_signups",
                                 "message": "too many keys requested from this network today; try again tomorrow, "
                                            "or set BAALEBOS_API_KEY if you already have one"}, status_code=429)
        return JSONResponse({"api_key": key})

    async def health() -> dict:
        return {"status": "ok", "service": "baalebos-ai"}

    for prefix in ("", "/webhook"):
        app.add_api_route(f"{prefix}/baalebos-ai", chat, methods=["POST"])
        app.add_api_route(f"{prefix}/baalebos-ai-signup", signup, methods=["POST"])
        app.add_api_route(f"{prefix}/baalebos-ai-health", health, methods=["GET"])


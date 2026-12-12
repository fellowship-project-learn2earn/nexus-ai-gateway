"""HTTP surface: OpenAI-compatible endpoints plus a health check.

POST /v1/chat/completions   chat, with SSE streaming (`stream: true`), tools and JSON mode
GET  /v1/models             the routable model ids ("auto" plus each configured provider); needs a valid key,
                             but does not count against its quota
GET  /health                liveness; per-provider detail for the master key
plus the n8n gateway's API (/baalebos-ai, -signup, -health; also under /webhook/), see legacy.py.

Responses are standard OpenAI objects. Gateway-specific information rides in an `x_baalebos` field (ignored by
OpenAI SDKs) and an `x-baalebos-provider` header: which provider answered and the failover path taken.

Every response also carries `x-baalebos-gateway: nexus-gateway/<version>`, so during the cut-over from n8n anyone
can tell which backend served a path. CORS is open by default (CORS_ALLOW_ORIGINS), matching n8n's webhooks.
"""
from __future__ import annotations

import json
import logging
import time
import uuid
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Optional

import httpx
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse

from . import __version__, legacy
from . import providers as prov
from .auth import Authenticator, PostgresQuotaStore, QuotaStore
from .breaker import Breaker
from .config import Settings
from .errors import APIError, UpstreamError
from .router import Router

log = logging.getLogger("nexus_gateway")
SERVER_HEADER = (b"x-baalebos-gateway", f"nexus-gateway/{__version__}".encode())


class ServedBy:
    """Pure ASGI middleware (it leaves streaming untouched) that stamps every response with SERVER_HEADER."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        async def stamped(message):
            if message["type"] == "http.response.start":
                message["headers"] = [*message.get("headers", []), SERVER_HEADER]
            await send(message)

        await self.app(scope, receive, stamped)

ROLES = {"system", "developer", "user", "assistant", "tool"}
SENSITIVE = legacy.SENSITIVE


def validate_chat_request(body: Any, max_input_chars: int) -> dict:
    if not isinstance(body, dict):
        raise APIError(400, "invalid_request", "request body must be a JSON object")
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        raise APIError(400, "invalid_messages", "messages must be a non-empty array")
    total = 0
    for i, m in enumerate(messages):
        if not isinstance(m, dict) or m.get("role") not in ROLES:
            raise APIError(400, "invalid_messages",
                           f"messages[{i}] needs a role of {', '.join(sorted(ROLES))}")
        content = m.get("content")
        if content is not None and not isinstance(content, (str, list)):
            raise APIError(400, "invalid_messages", f"messages[{i}].content must be a string, an array or null")
        if content is None and m["role"] != "assistant":
            raise APIError(400, "invalid_messages", f"messages[{i}].content is required")
        total += len(prov.content_text(content))
    if total > max_input_chars:
        raise APIError(413, "input_too_long", f"messages total {total} characters; the limit is {max_input_chars}")
    if "stream" in body and not isinstance(body["stream"], bool):
        raise APIError(400, "invalid_stream", "stream must be a boolean")
    if "tools" in body and body["tools"] is not None and not isinstance(body["tools"], list):
        raise APIError(400, "invalid_tools", "tools must be an array")
    return body


def _classify(req: dict) -> Optional[str]:
    text = " ".join(prov.content_text(m.get("content")) for m in req["messages"] if m["role"] == "user").lower()
    if any(word in text for word in SENSITIVE):
        return "message looks sensitive; it was sent to third-party free-tier providers"
    return None


def create_app(settings: Optional[Settings] = None, *, http_client: Optional[httpx.AsyncClient] = None,
               quota: Optional[QuotaStore] = None, breaker: Optional[Breaker] = None) -> FastAPI:
    settings = settings or Settings.from_env()
    pool_providers = prov.load_providers(settings.env)
    breaker = breaker or Breaker(settings.cooldown_s, settings.failure_threshold, settings.failure_cooldown_s)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        http = http_client or httpx.AsyncClient(
            limits=httpx.Limits(max_connections=200, max_keepalive_connections=50),
            timeout=settings.provider_timeout_s)
        store, pool = quota, None
        if store is None and settings.database_url:
            import asyncpg  # imported lazily so tests and DB-less deployments don't need it

            # min_size=0: connect on first use, so the gateway starts (and the master key works) even while the
            # database is down; keyed requests get 503 until it is back.
            pool = await asyncpg.create_pool(settings.database_url, min_size=0, max_size=10)
            store = PostgresQuotaStore(pool, settings.sql_dir, settings.public_daily_cap)
            state = await store.diagnose()
            if state == "schema_outdated":
                log.error("the database schema is out of date: run sql/schema.sql on it. Until then every keyed "
                          "request fails with 503; only the master key works")
            elif state == "unreachable":
                log.warning("the database is unreachable: keyed requests fail with 503 until it is back; "
                            "the master key keeps working")
        if store is None:
            log.warning("DATABASE_URL is not set: only the master key (GATEWAY_API_KEY) is accepted")
        if not pool_providers:
            log.warning("no provider API keys are set: every chat request will fail with 503")
        app.state.auth = Authenticator(settings.master_key, store)
        app.state.router = Router(pool_providers, breaker, http, settings.provider_timeout_s, settings.deadline_s)
        try:
            yield
        finally:
            if http_client is None:
                await http.aclose()
            if pool is not None:
                await pool.close()

    app = FastAPI(title="Baalebos AI Gateway", version=__version__, lifespan=lifespan,
                  docs_url=None, redoc_url=None, openapi_url=None)
    if settings.cors_allow_origins:
        app.add_middleware(CORSMiddleware, allow_origins=list(settings.cors_allow_origins), allow_credentials=False,
                           allow_methods=["GET", "POST", "OPTIONS"],
                           allow_headers=["Authorization", "Content-Type", "x-api-key"],
                           expose_headers=["x-baalebos-provider", "x-baalebos-gateway", "Retry-After"], max_age=600)
    app.add_middleware(ServedBy)

    @app.exception_handler(APIError)
    async def api_error(_: Request, exc: APIError) -> JSONResponse:
        body = exc.body()
        attempts = getattr(exc, "attempts", None)
        if attempts is not None:
            body["x_baalebos"] = {"routing": [a.public(debug=False) for a in attempts]}
        return JSONResponse(body, status_code=exc.status, headers=exc.headers)

    @app.get("/health")
    async def health(request: Request) -> dict:
        router: Router = request.app.state.router
        available = [p for p in router.providers if router.breaker.available(p.id)]
        out: dict = {"status": "ok" if available else "degraded", "version": __version__,
                     "providers_available": len(available), "providers_configured": len(router.providers)}
        if request.app.state.auth.is_master(request.headers):
            store = request.app.state.auth.quota
            out["database"] = await store.diagnose() if store is not None else "not_configured"
            out["providers"] = {p.id: {"provider": p.name, "model": p.model, **router.breaker.snapshot(p.id)}
                                for p in router.providers}
        return out

    @app.get("/v1/models")
    async def models(request: Request) -> dict:
        await request.app.state.auth.authenticate(request.headers)  # a valid key; listing models is not a request
        router: Router = request.app.state.router
        created = int(time.time())
        data = [{"id": "auto", "object": "model", "created": created, "owned_by": "baalebos",
                 "x_baalebos": {"description": "fail over across every configured provider"}}]
        for p in router.providers:
            data.append({"id": p.id, "object": "model", "created": created, "owned_by": p.name,
                         "x_baalebos": {"upstream_model": p.model, "supports_tools": p.supports_tools,
                                        "supports_json": p.supports_json,
                                        "available": router.breaker.available(p.id)}})
        return {"object": "list", "data": data}

    @app.post("/v1/chat/completions")
    async def chat_completions(request: Request):
        length = request.headers.get("content-length")
        if length and length.isdigit() and int(length) > settings.max_body_bytes:
            raise APIError(413, "body_too_large", f"request body exceeds {settings.max_body_bytes} bytes")
        principal = await request.app.state.auth.authorize(request.headers)
        try:
            raw = await request.json()
        except ValueError as exc:
            raise APIError(400, "invalid_json", "request body is not valid JSON") from exc
        req = validate_chat_request(raw, settings.max_input_chars)
        debug = principal.is_master and req.get("debug") is True
        router: Router = request.app.state.router
        warning = _classify(req)
        completion_id = f"chatcmpl-{uuid.uuid4().hex}"
        created = int(time.time())

        if not req.get("stream"):
            routed, result = await router.complete(req)
            extra: dict = {"provider": routed.provider.name,
                           "routing": [a.public(debug) for a in routed.attempts]}
            if warning:
                extra["warning"] = warning
            body = {"id": completion_id, "object": "chat.completion", "created": created,
                    "model": routed.provider.id, "choices": result["choices"], "usage": result.get("usage"),
                    "x_baalebos": extra}
            return JSONResponse(body, headers={"x-baalebos-provider": routed.provider.id})

        routed, chunks = await router.stream(req)
        include_usage = bool((req.get("stream_options") or {}).get("include_usage"))

        async def sse() -> AsyncIterator[bytes]:
            def frame(obj: dict) -> bytes:
                return f"data: {json.dumps(obj, separators=(',', ':'))}\n\n".encode()

            usage = None
            try:
                async for chunk in chunks:
                    usage = chunk.get("usage") or usage
                    if not chunk.get("choices"):
                        continue
                    yield frame({"id": completion_id, "object": "chat.completion.chunk", "created": created,
                                 "model": routed.provider.id, "choices": chunk["choices"]})
            except UpstreamError as err:
                log.warning("stream from %s failed mid-response: %s", routed.provider.id, err)
                yield frame(APIError(502, "upstream_stream_error",
                                     "the provider failed mid-response; the answer is incomplete").body())
                yield b"data: [DONE]\n\n"
                return
            if include_usage:
                yield frame({"id": completion_id, "object": "chat.completion.chunk", "created": created,
                             "model": routed.provider.id, "choices": [], "usage": usage})
            yield b"data: [DONE]\n\n"

        return StreamingResponse(sse(), media_type="text/event-stream",
                                 headers={"x-baalebos-provider": routed.provider.id, "Cache-Control": "no-cache",
                                          "X-Accel-Buffering": "no"})

    legacy.register(app, settings)
    return app

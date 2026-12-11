"""Fixtures: an app wired to a scripted fake of every upstream provider, no network, no database."""
from __future__ import annotations

import json
from typing import Callable, Dict, List

import httpx
import pytest

from nexus_gateway.app import create_app
from nexus_gateway.breaker import Breaker
from nexus_gateway.config import Settings

MASTER = "master-key-for-tests"
ALL_KEYS = {"GROQ_API_KEY": "k1", "CEREBRAS_API_KEY": "k2", "OPENROUTER_API_KEY": "k3", "GOOGLE_API_KEY": "k4",
            "MISTRAL_API_KEY": "k5", "COHERE_API_KEY": "k6", "GITHUB_TOKEN": "k7", "SAMBANOVA_API_KEY": "k8",
            "HF_API_KEY": "k9"}

HOSTS = {"groq": "api.groq.com", "cerebras": "api.cerebras.ai", "openrouter": "openrouter.ai",
         "gemini": "generativelanguage.googleapis.com", "mistral": "api.mistral.ai", "cohere": "api.cohere.com",
         "github": "models.inference.ai.azure.com", "sambanova": "api.sambanova.ai",
         "hf": "router.huggingface.co"}


def openai_reply(text="hello", **extra):
    msg = {"role": "assistant", "content": text, **extra}
    return httpx.Response(200, json={"choices": [{"index": 0, "message": msg, "finish_reason": "stop"}],
                                     "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5}})


def sse_reply(*pieces, finish="stop"):
    lines = [{"choices": [{"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}]}]
    lines += [{"choices": [{"index": 0, "delta": {"content": p}, "finish_reason": None}]} for p in pieces]
    lines += [{"choices": [{"index": 0, "delta": {}, "finish_reason": finish}]}]
    body = "".join(f"data: {json.dumps(x)}\n\n" for x in lines) + "data: [DONE]\n\n"
    return httpx.Response(200, text=body, headers={"content-type": "text/event-stream"})


class Upstream:
    """Scripted providers. handlers maps a HOSTS key to a callable(request) -> httpx.Response (or raises)."""

    def __init__(self):
        self.handlers: Dict[str, Callable[[httpx.Request], httpx.Response]] = {}
        self.calls: List[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        for name, host in HOSTS.items():
            if request.url.host == host and name in self.handlers:
                return self.handlers[name](request)
        if request.url.host == HOSTS["gemini"]:
            return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": "gemini says"}]},
                                                             "finishReason": "STOP"}]})
        if request.url.host == HOSTS["cohere"]:
            return httpx.Response(200, json={"message": {"content": [{"type": "text", "text": "cohere says"}]},
                                             "finish_reason": "COMPLETE"})
        body = json.loads(request.content)
        if body.get("stream"):
            return sse_reply("default ", "answer")
        return openai_reply("default-answer")

    def hosts(self):
        return [r.url.host for r in self.calls]

    def bodies(self, name):
        return [json.loads(r.content) for r in self.calls if r.url.host == HOSTS[name]]


class FakeQuota:
    def __init__(self, keys=None, fail=False):
        self.keys = dict(keys or {})  # key -> remaining requests
        self.fail = fail
        self.checked: List[str] = []

    async def check(self, api_key):
        self.checked.append(api_key)
        if self.fail:
            raise ConnectionError("db down")
        if api_key not in self.keys:
            return False, False
        if self.keys[api_key] <= 0:
            return False, True
        self.keys[api_key] -= 1
        return True, True


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture
def upstream():
    return Upstream()


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
async def make_client(upstream, clock):
    """make_client(env=..., quota=...) -> httpx.AsyncClient talking to the app in-process."""
    clients = []

    async def make(env=None, quota=None, **extra_env):
        settings = Settings.from_env({**ALL_KEYS, "GATEWAY_API_KEY": MASTER, **(env or {}), **extra_env})
        breaker = Breaker(settings.cooldown_s, settings.failure_threshold, settings.failure_cooldown_s, clock=clock)
        http = httpx.AsyncClient(transport=httpx.MockTransport(upstream))
        app = create_app(settings, http_client=http, quota=quota, breaker=breaker)
        ctx = app.router.lifespan_context(app)
        await ctx.__aenter__()
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gw",
                                   headers={"Authorization": f"Bearer {MASTER}"})
        client.app = app
        clients.append((client, ctx, http))
        return client

    yield make
    for client, ctx, http in clients:
        await client.aclose()
        await ctx.__aexit__(None, None, None)
        await http.aclose()

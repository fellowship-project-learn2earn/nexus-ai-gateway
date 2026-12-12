"""Cut-over readiness: parity with n8n's webhooks (CORS, settings), the backend marker header, and the smoke-test
tool run against each cut-over stage (docs/CUTOVER.md)."""
import json

import httpx
import pytest
from conftest import MASTER, gemini_sse

from nexus_gateway import __version__, smoke
from nexus_gateway.config import Settings


# ---- parity -------------------------------------------------------------------------------------------
async def test_every_response_says_which_backend_served_it(make_client):
    c = await make_client()
    for resp in (await c.get("/health"), await c.get("/webhook/baalebos-ai-health"),
                 await c.post("/v1/chat/completions", json={"model": "auto", "messages": []})):
        assert resp.headers["x-baalebos-gateway"] == f"nexus-gateway/{__version__}"


async def test_streams_carry_the_marker_too(make_client):
    c = await make_client()
    async with c.stream("POST", "/v1/chat/completions", json={
            "model": "auto", "stream": True, "messages": [{"role": "user", "content": "hi"}]}) as r:
        assert r.headers["x-baalebos-gateway"].startswith("nexus-gateway/")
        assert "data: [DONE]" in (await r.aread()).decode()


async def test_cors_is_open_by_default_like_n8n_webhooks(make_client):
    c = await make_client()
    pre = await c.options("/webhook/baalebos-ai", headers={
        "Origin": "https://app.example", "Access-Control-Request-Method": "POST",
        "Access-Control-Request-Headers": "x-api-key, content-type"})
    assert pre.status_code == 200 and pre.headers["access-control-allow-origin"] == "*"
    assert "x-api-key" in pre.headers["access-control-allow-headers"].lower()
    r = await c.get("/health", headers={"Origin": "https://app.example"})
    assert r.headers["access-control-allow-origin"] == "*"
    assert "x-baalebos-provider" in r.headers["access-control-expose-headers"]


async def test_cors_can_be_restricted_or_disabled(make_client):
    c = await make_client(env={"CORS_ALLOW_ORIGINS": "https://a.example, https://b.example"})
    ok = await c.get("/health", headers={"Origin": "https://b.example"})
    assert ok.headers["access-control-allow-origin"] == "https://b.example"
    other = await c.get("/health", headers={"Origin": "https://evil.example"})
    assert "access-control-allow-origin" not in other.headers
    off = await make_client(env={"CORS_ALLOW_ORIGINS": ""})
    assert "access-control-allow-origin" not in (await off.get("/health", headers={"Origin": "https://a.example"})).headers


@pytest.mark.parametrize("env, expected", [
    ({}, 60.0),
    ({"GATEWAY_DEADLINE_MS": "45000"}, 45.0),            # the n8n variable carries over
    ({"GATEWAY_DEADLINE_S": "20", "GATEWAY_DEADLINE_MS": "45000"}, 20.0),
])
def test_deadline_accepts_the_n8n_variable(env, expected):
    assert Settings.from_env(env).deadline_s == expected


# ---- a provider stream cut off part-way is reported, never passed on as a complete answer -------------------
def _cut_openai(request):
    return httpx.Response(200, text="data: " + json.dumps({"choices": [{"index": 0, "delta": {"content": "par"}}]})
                          + "\n\n", headers={"content-type": "text/event-stream"})


def _cut_cohere(request):
    events = [{"type": "message-start", "delta": {"message": {"role": "assistant"}}},
              {"type": "content-delta", "index": 0, "delta": {"message": {"content": {"text": "par"}}}}]
    return httpx.Response(200, text="".join(f"data: {json.dumps(e)}\n\n" for e in events),
                          headers={"content-type": "text/event-stream"})


@pytest.mark.parametrize("name, model, handler", [
    ("groq", "groq-llama-3.3-70b", _cut_openai),
    ("gemini", "gemini-flash", lambda r: gemini_sse({"text": "par"}, finish=None)),
    ("cohere", "cohere-command", _cut_cohere),
])
async def test_a_truncated_provider_stream_ends_in_an_error_event(make_client, upstream, name, model, handler):
    upstream.handlers[name] = handler
    c = await make_client()
    async with c.stream("POST", "/v1/chat/completions", json={
            "model": model, "stream": True, "messages": [{"role": "user", "content": "hi"}]}) as r:
        text = (await r.aread()).decode()
    events = [json.loads(line[6:]) for line in text.splitlines() if line.startswith("data: {")]
    text_seen = "".join(c["delta"].get("content") or "" for e in events for c in e.get("choices", []))
    assert text_seen == "par"
    assert events[-1]["error"]["code"] == "upstream_stream_error"
    assert not any(c.get("finish_reason") for e in events for c in e.get("choices", []))


async def test_a_stream_that_finishes_without_done_is_still_complete(make_client, upstream):
    """Some OpenAI-style providers send a finish_reason and close without [DONE]: that is a complete answer."""
    upstream.handlers["groq"] = lambda r: httpx.Response(200, text="".join(
        f"data: {json.dumps(e)}\n\n" for e in [{"choices": [{"index": 0, "delta": {"content": "whole"}}]},
                                               {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}]),
        headers={"content-type": "text/event-stream"})
    c = await make_client()
    async with c.stream("POST", "/v1/chat/completions", json={
            "model": "groq-llama-3.3-70b", "stream": True, "messages": [{"role": "user", "content": "hi"}]}) as r:
        text = (await r.aread()).decode()
    assert '"error"' not in text and text.rstrip().endswith("data: [DONE]")


# ---- the smoke-test tool ----------------------------------------------------------------------------------
class FakeN8n:
    """What the n8n gateway answers: the legacy webhooks, no /v1, no marker header."""

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/webhook/baalebos-ai-health":
            return httpx.Response(200, json={"status": "ok", "service": "baalebos-ai"})
        if path == "/webhook/baalebos-ai-signup":
            return httpx.Response(200, json={"api_key": "n8n-minted-key"})
        if path == "/webhook/baalebos-ai":
            if request.headers.get("x-api-key") not in ("good-key", "n8n-minted-key"):
                return httpx.Response(401, json={"error": "unauthorized", "statusCode": 401})
            return httpx.Response(200, json={"success": True, "text": "pong", "usedModel": "groq-llama-3.3-70b"})
        message = f"The requested webhook \"{path}\" is not registered."
        return httpx.Response(404, json={"code": 404, "message": message})


class Split(httpx.BaseTransport):
    """A Cloudflare Tunnel with path rules: matching paths go to the live gateway, the rest to n8n."""

    def __init__(self, gateway_origin, gateway_paths):
        self.real = httpx.HTTPTransport()
        self.n8n = httpx.MockTransport(FakeN8n())
        self.gateway = httpx.URL(gateway_origin)
        self.gateway_paths = gateway_paths

    def handle_request(self, request):
        if any(request.url.path.startswith(p) for p in self.gateway_paths):
            request.url = request.url.copy_with(scheme=self.gateway.scheme, host=self.gateway.host,
                                                port=self.gateway.port)
            return self.real.handle_request(request)
        return self.n8n.handle_request(request)


PUBLIC = "https://gateway.example"


def test_smoke_stage_b_passes_against_the_gateway_with_a_key(live_gateway, capsys):
    base, upstream, quota = live_gateway
    assert smoke.main([base, "--stage", "b", "--key", MASTER, "--timeout", "10"]) == 0
    out = capsys.readouterr().out
    assert out.count("PASS") == 8 and "FAIL" not in out and "all checks passed" in out


def test_smoke_signup_mints_a_key_for_the_chat_checks(live_gateway, capsys, monkeypatch):
    base, upstream, quota = live_gateway
    monkeypatch.delenv("BAALEBOS_SMOKE_KEY", raising=False)
    assert smoke.main([base, "--stage", "b", "--signup", "--timeout", "10"]) == 0
    assert len(quota.signups) == 1 and "PASS  signup" in capsys.readouterr().out


def test_smoke_without_a_key_runs_only_the_unauthenticated_checks(live_gateway, capsys, monkeypatch):
    base, *_ = live_gateway
    monkeypatch.delenv("BAALEBOS_SMOKE_KEY", raising=False)
    assert smoke.main([base, "--stage", "b"]) == 0
    out = capsys.readouterr().out
    assert out.count("PASS") == 4 and "SKIP  chat checks" in out


def test_smoke_stage_before_and_rollback_pass_against_n8n(capsys):
    for stage in ("before", "rollback"):
        assert smoke.run(PUBLIC, stage, "good-key", False, 5, transport=httpx.MockTransport(FakeN8n())) == 0
    assert "falls back to the legacy API" in capsys.readouterr().out


def test_smoke_stage_a_splits_v1_to_the_gateway_and_keeps_legacy_on_n8n(live_gateway, capsys):
    base, upstream, quota = live_gateway
    quota.keys["good-key"] = 10  # one key valid on both backends, as with the shared api_keys table
    assert smoke.run(PUBLIC, "a", "good-key", False, 10, transport=Split(base, ["/v1/", "/health"])) == 0
    out = capsys.readouterr().out
    assert out.count("PASS") == 8 and "PASS  legacy chat" in out and "n8n, groq-llama-3.3-70b" in out
    # /v1 chat and stream hit the gateway and count against the key; /v1/models checks it without counting;
    # legacy chat hit n8n
    assert quota.checked.count("good-key") == 2 and quota.verified.count("good-key") == 1


def test_smoke_catches_a_path_served_by_the_wrong_backend(live_gateway, capsys):
    base, *_ = live_gateway
    # stage b claimed, but the tunnel still sends the legacy paths to n8n
    assert smoke.run(PUBLIC, "b", None, False, 10, transport=Split(base, ["/v1/", "/health"])) == 1
    out = capsys.readouterr().out
    assert "served by n8n, expected gateway" in out
    # stage "before" claimed, but /v1 is already routed: the check notices
    assert smoke.run(PUBLIC, "before", None, False, 10, transport=Split(base, ["/v1/", "/health"])) == 1
    assert "served by gateway, expected n8n" in capsys.readouterr().out


def test_smoke_reports_a_failed_stream(live_gateway, capsys):
    base, upstream, _ = live_gateway
    upstream.handlers["groq"] = lambda r: httpx.Response(
        200, text="data: " + json.dumps({"choices": [{"index": 0, "delta": {"content": "po"}}]}) + "\n\n",
        headers={"content-type": "text/event-stream"}) if json.loads(r.content).get("stream") else httpx.Response(
        200, json={"choices": [{"message": {"content": "pong"}, "finish_reason": "stop"}]})
    assert smoke.main([base, "--stage", "b", "--key", MASTER, "--timeout", "10"]) == 1
    assert "FAIL  /v1 streaming chat" in capsys.readouterr().out


def test_smoke_rejects_a_url_without_a_scheme(capsys):
    with pytest.raises(SystemExit):
        smoke.main(["gateway.example", "--stage", "b"])

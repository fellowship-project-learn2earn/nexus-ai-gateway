"""The n8n-compatible API: /baalebos-ai, -signup, -health (and the same under /webhook/)."""
import asyncio
import socket
import threading

import httpx
import pytest
from conftest import ALL_KEYS, HOSTS, MASTER, FakeQuota, Upstream

from nexus_gateway.app import create_app
from nexus_gateway.config import Settings


async def ask(client, path="/webhook/baalebos-ai", headers=None, **body):
    return await client.post(path, json=body, headers=headers or {})


# ---- chat --------------------------------------------------------------------------------------------
@pytest.mark.parametrize("path", ["/baalebos-ai", "/webhook/baalebos-ai"])
async def test_auto_mode_returns_the_n8n_response_shape(make_client, upstream, path):
    c = await make_client()
    upstream.handlers["groq"] = lambda r: httpx.Response(500)
    r = await ask(c, path, message="hi", temperature=0.3)
    assert r.status_code == 200
    body = r.json()
    assert body["success"] is True and body["text"] == body["output"] == "default-answer"
    assert body["usedModel"] == "cerebras-llama3.1-8b" and body["provider"] == "cerebras"
    assert body["mode"] == "auto" and body["classification"] == "general" and body["statusCode"] == 200
    assert [(s["model"], s["ok"]) for s in body["routingSummary"]] == [
        ("groq-llama-3.3-70b", False), ("cerebras-llama3.1-8b", True)]
    assert upstream.bodies("cerebras")[0]["messages"] == [{"role": "user", "content": "hi"}]
    assert upstream.bodies("cerebras")[0]["temperature"] == 0.3


async def test_temperature_is_clamped_to_the_legacy_range(make_client, upstream):
    c = await make_client()
    await ask(c, message="hi", temperature=1.8)
    await ask(c, message="hi", temperature="hot")
    assert upstream.bodies("groq")[0]["temperature"] == 1.0 and "temperature" not in upstream.bodies("groq")[1]


async def test_manual_mode_and_alias(make_client, upstream):
    c = await make_client()
    r = await ask(c, message="hi", mode="manual", model="hf-mistral-7b")
    assert r.json()["usedModel"] == "hf-qwen2.5-7b" and upstream.hosts() == [HOSTS["hf"]]


@pytest.mark.parametrize("body", [{"mode": "manual", "model": "nope"}, {"mode": "manual"}])
async def test_manual_mode_unknown_model_is_400_listing_ids(make_client, body):
    c = await make_client()
    r = await ask(c, message="hi", **body)
    assert r.status_code == 400 and r.json()["error"] == "unknown_model"
    assert "groq-llama-3.3-70b" in r.json()["message"]


async def test_fallback_mode_uses_the_models_order(make_client, upstream):
    c = await make_client()
    r = await ask(c, message="hi", mode="fallback", models=["cohere-command", "groq-llama-3.3-70b"])
    assert r.json()["usedModel"] == "cohere-command" and upstream.hosts() == [HOSTS["cohere"]]


async def test_fanout_asks_everyone_and_returns_each_text(make_client, upstream):
    c = await make_client()
    upstream.handlers["mistral"] = lambda r: httpx.Response(500)
    r = await ask(c, message="hi", mode="fanout", models=["gemini-flash", "mistral-small", "cohere-command"])
    body = r.json()
    assert body["success"] and body["mode"] == "fanout" and body["usedModel"] == "gemini-flash"
    summary = {s["model"]: s for s in body["routingSummary"]}
    assert summary["gemini-flash"]["text"] == "gemini says" and summary["cohere-command"]["text"] == "cohere says"
    assert summary["mistral-small"]["ok"] is False and "text" not in summary["mistral-small"]
    assert sorted(upstream.hosts()) == sorted([HOSTS["gemini"], HOSTS["mistral"], HOSTS["cohere"]])


async def test_fanout_without_models_asks_every_provider(make_client, upstream):
    c = await make_client()
    r = await ask(c, message="hi", mode="fanout")
    assert len(r.json()["routingSummary"]) == 9 and len(upstream.calls) == 9


async def test_all_failing_is_a_502_with_success_false(make_client, upstream):
    c = await make_client()
    for name in HOSTS:
        upstream.handlers[name] = lambda r: httpx.Response(503, text="secret upstream detail")
    r = await ask(c, message="hi")
    body = r.json()
    assert r.status_code == 502 and body["success"] is False and body["error"] == "all_providers_failed"
    assert len(body["routingSummary"]) == 9 and "secret upstream detail" not in r.text
    r = await ask(c, message="hi", debug=True)
    assert "secret upstream detail" in r.text  # master key + debug


@pytest.mark.parametrize("body, status, code", [
    ({}, 400, "bad_request"),
    ({"message": "   "}, 400, "bad_request"),
    ({"message": 42}, 400, "bad_request"),
])
async def test_validation(make_client, body, status, code):
    c = await make_client()
    r = await c.post("/webhook/baalebos-ai", json=body)
    assert r.status_code == status and r.json()["error"] == code


async def test_too_long_is_413(make_client):
    c = await make_client(MAX_INPUT_CHARS="5")
    r = await ask(c, message="123456")
    assert r.status_code == 413 and r.json()["error"] == "message_too_long"


async def test_unknown_mode_falls_back_to_auto_and_sensitive_warning(make_client):
    c = await make_client()
    r = await ask(c, message="my password is hunter2", mode="smart")
    assert r.json()["mode"] == "auto" and r.json()["classification"] == "sensitive" and r.json()["warning"]


# ---- auth errors keep the n8n shape ------------------------------------------------------------------
async def test_auth_errors_use_legacy_codes(make_client):
    quota = FakeQuota({"used-up": 0})
    c = await make_client(quota=quota)
    c.headers.pop("Authorization")
    r = await ask(c, message="hi")
    assert r.status_code == 401 and r.json()["error"] == "unauthorized"
    r = await ask(c, message="hi", headers={"x-api-key": "used-up"})
    assert r.status_code == 429 and r.json()["error"] == "rate_limited"
    quota.fail = True
    r = await ask(c, message="hi", headers={"x-api-key": "whatever"})
    assert r.status_code == 503 and r.json()["error"] == "service_unavailable"


# ---- signup and health -------------------------------------------------------------------------------
async def test_signup_mints_keys_and_rate_limits_per_network(make_client):
    quota = FakeQuota()
    c = await make_client(quota=quota, SIGNUPS_PER_IP_PER_DAY="2", IP_HASH_SALT="pepper")
    hdr = {"cf-connecting-ip": "203.0.113.7", "x-forwarded-for": "10.0.0.1"}
    keys = [(await c.post("/webhook/baalebos-ai-signup", headers=hdr)).json().get("api_key") for _ in range(2)]
    assert all(k and k.startswith("minted-") for k in keys)
    r = await c.post("/baalebos-ai-signup", headers=hdr)
    assert r.status_code == 429 and r.json()["error"] == "too_many_signups"
    assert quota.signups[0] == ("203.0.113.7", 2, "pepper")
    r = await ask(c, message="hi", headers={"Authorization": "", "x-api-key": keys[0]})
    assert r.status_code == 200  # a minted key works straight away


async def test_signup_client_ip_order(make_client):
    quota = FakeQuota()
    c = await make_client(quota=quota)
    await c.post("/baalebos-ai-signup", headers={"x-real-ip": "198.51.100.2", "x-forwarded-for": "1.1.1.1"})
    await c.post("/baalebos-ai-signup", headers={"x-forwarded-for": "spoofed, 192.0.2.9"})
    await c.post("/baalebos-ai-signup")
    assert [s[0] for s in quota.signups] == ["198.51.100.2", "192.0.2.9", "127.0.0.1"]


async def test_signup_without_a_database_is_503(make_client):
    c = await make_client()
    r = await c.post("/baalebos-ai-signup")
    assert r.status_code == 503 and r.json()["error"] == "service_unavailable"
    c2 = await make_client(quota=FakeQuota(fail=True))
    assert (await c2.post("/baalebos-ai-signup")).status_code == 503


async def test_legacy_health_needs_no_key(make_client):
    c = await make_client()
    c.headers.pop("Authorization")
    for path in ("/baalebos-ai-health", "/webhook/baalebos-ai-health"):
        assert (await c.get(path)).json() == {"status": "ok", "service": "baalebos-ai"}


# ---- acceptance: the Python SDK against a real server ------------------------------------------------
@pytest.fixture
def live_gateway():
    """The app under uvicorn on a real port, with scripted providers and an in-memory key store."""
    import uvicorn

    upstream = Upstream()
    quota = FakeQuota()
    settings = Settings.from_env({**ALL_KEYS, "GATEWAY_API_KEY": MASTER})

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    holder = {}

    def run():
        async def main():
            http = httpx.AsyncClient(transport=httpx.MockTransport(upstream))
            app = create_app(settings, http_client=http, quota=quota)
            server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
            holder["server"] = server
            await server.serve()
        asyncio.run(main())

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    for _ in range(100):
        server = holder.get("server")
        if server is not None and server.started:
            break
        threading.Event().wait(0.05)
    yield f"http://127.0.0.1:{port}", upstream, quota
    holder["server"].should_exit = True
    thread.join(timeout=5)


def test_python_sdk_1x_works_unchanged(live_gateway, tmp_path, monkeypatch):
    baalebos_ai = pytest.importorskip("baalebos_ai")
    base, upstream, quota = live_gateway
    monkeypatch.setenv("BAALEBOS_CONFIG_DIR", str(tmp_path))
    monkeypatch.delenv("BAALEBOS_API_KEY", raising=False)
    monkeypatch.setenv("BAALEBOS_API_STYLE", "legacy")  # the one-prompt protocol 1.x speaks

    client = baalebos_ai.BaalebosAI(api_url=f"{base}/webhook/baalebos-ai")
    assert client.chat("hello") == "default-answer"  # registered a key on first use, then chatted
    assert len(quota.signups) == 1 and client.api_key.startswith("minted-")
    raw = client.chat_raw("hi", mode="manual", model="mistral-small")
    assert raw["usedModel"] == "mistral-small" and raw["success"] is True
    assert client.status() == {"status": "ok", "service": "baalebos-ai"}

    upstream.handlers["groq"] = lambda r: httpx.Response(
        200, json={"choices": [{"message": {"content": '```json\n{"severity": "low"}\n```'}}]})
    assert client.chat_json("triage", "disk 80% full", required_keys=["severity"]) == {"severity": "low"}

    with pytest.raises(baalebos_ai.BaalebosRequestError):
        client.chat("hi", mode="manual", model="no-such-model")


def test_python_sdk_speaks_v1_against_the_gateway(live_gateway, tmp_path, monkeypatch):
    baalebos_ai = pytest.importorskip("baalebos_ai")
    if not hasattr(baalebos_ai.BaalebosAI, "stream"):
        pytest.skip("installed baalebos_ai predates /v1 support")
    base, upstream, quota = live_gateway
    monkeypatch.setenv("BAALEBOS_CONFIG_DIR", str(tmp_path))
    monkeypatch.delenv("BAALEBOS_API_KEY", raising=False)
    monkeypatch.delenv("BAALEBOS_API_STYLE", raising=False)

    # the documented legacy URL, in auto mode: the SDK finds /v1 on this host and uses it
    client = baalebos_ai.BaalebosAI(api_url=f"{base}/webhook/baalebos-ai")
    assert client.chat("hello", system="be brief") == "default-answer"
    assert client.api_style == "v1" and len(quota.signups) == 1
    sent = upstream.bodies("groq")[-1]["messages"]
    assert sent == [{"role": "system", "content": "be brief"}, {"role": "user", "content": "hello"}]
    assert "".join(client.stream("hello")) == "default answer"  # real SSE through the gateway

    raw = client.chat_raw("hi", mode="manual", model="mistral-small")
    assert raw["usedModel"] == "mistral-small" and raw["provider"] and raw["routingSummary"]
    assert raw["completion"]["object"] == "chat.completion"
    convo = [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "hello"},
             {"role": "user", "content": "again"}]
    assert client.chat(messages=convo) == "default-answer"
    assert upstream.bodies("groq")[-1]["messages"] == convo
    assert client.chat_raw("x", mode="fanout")["success"] is True  # fanout still goes through the legacy API
    with pytest.raises(baalebos_ai.BaalebosRequestError, match="no-such-model"):
        client.chat("hi", model="no-such-model")

    async def async_side():
        async with baalebos_ai.AsyncBaalebosAI(api_url=base, api_style="v1") as aclient:
            return [p async for p in aclient.stream("hi")]

    assert "".join(asyncio.run(async_side())) == "default answer"
    assert not (tmp_path / "endpoints.json").exists()  # nothing to remember: /v1 is here

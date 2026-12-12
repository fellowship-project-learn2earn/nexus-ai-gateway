"""Authentication, quotas, circuit breaking, /v1/models and /health."""
import httpx
import pytest
from conftest import HOSTS, MASTER, FakeQuota

from nexus_gateway.auth import _is_master, presented_key

USER = [{"role": "user", "content": "hi"}]


async def chat(client, headers=None, **body):
    body.setdefault("messages", USER)
    return await client.post("/v1/chat/completions", json=body, headers=headers or {})


# ---- auth --------------------------------------------------------------------------------------------
def test_presented_key_sources():
    assert presented_key({"authorization": "Bearer abc"}) == "abc"
    assert presented_key({"authorization": "bearer  abc "}) == "abc"
    assert presented_key({"x-api-key": "xyz"}) == "xyz"
    assert presented_key({"authorization": "Basic abc", "x-api-key": "xyz"}) == "xyz"
    assert presented_key({}) == ""


def test_master_comparison_refuses_empty_values():
    assert _is_master("m", "m") and not _is_master("m", "n") and not _is_master("m", "mm")
    assert not _is_master("", "") and not _is_master("", "m") and not _is_master("m", "")


async def test_missing_and_wrong_keys_are_401(make_client):
    c = await make_client()
    c.headers.pop("Authorization")
    r = await chat(c)
    assert r.status_code == 401 and r.json()["error"]["code"] == "missing_api_key"
    assert r.json()["error"]["type"] == "authentication_error"
    r = await chat(c, headers={"Authorization": "Bearer wrong"})
    assert r.status_code == 401 and r.json()["error"]["code"] == "invalid_api_key"


async def test_unset_master_key_never_matches(make_client):
    c = await make_client(GATEWAY_API_KEY="")
    r = await chat(c, headers={"Authorization": "Bearer "})
    assert r.status_code == 401


async def test_database_keys_and_daily_limit(make_client):
    quota = FakeQuota({"user-key": 1})
    c = await make_client(quota=quota)
    c.headers.pop("Authorization")  # Authorization wins over x-api-key when both are sent
    r = await chat(c, headers={"Authorization": "Bearer user-key"})
    assert r.status_code == 200
    r = await chat(c, headers={"x-api-key": "user-key"})
    assert r.status_code == 429 and r.json()["error"]["code"] == "daily_limit_reached"
    assert r.json()["error"]["type"] == "rate_limit_error"
    r = await chat(c, headers={"Authorization": "Bearer nobody"})
    assert r.status_code == 401


async def test_master_key_bypasses_the_database(make_client):
    quota = FakeQuota(fail=True)
    c = await make_client(quota=quota)
    assert (await chat(c)).status_code == 200 and quota.checked == []


async def test_database_outage_is_503_for_user_keys(make_client):
    c = await make_client(quota=FakeQuota(fail=True))
    r = await chat(c, headers={"Authorization": "Bearer user-key"})
    assert r.status_code == 503 and r.json()["error"]["code"] == "key_service_unavailable"


async def test_one_request_counts_once_despite_failover(make_client, upstream):
    quota = FakeQuota({"user-key": 10})
    c = await make_client(quota=quota)
    upstream.handlers["groq"] = lambda r: httpx.Response(500)
    upstream.handlers["cerebras"] = lambda r: httpx.Response(500)
    assert (await chat(c, headers={"Authorization": "Bearer user-key"})).status_code == 200
    assert quota.checked == ["user-key"] and quota.keys["user-key"] == 9


async def test_debug_is_ignored_for_non_admins(make_client, upstream):
    c = await make_client(quota=FakeQuota({"user-key": 5}))
    upstream.handlers["groq"] = lambda r: httpx.Response(500, text="internal secret")
    r = await chat(c, headers={"Authorization": "Bearer user-key"}, debug=True)
    assert "internal secret" not in r.text


# ---- circuit breaker ---------------------------------------------------------------------------------
async def test_429_opens_the_circuit_for_retry_after(make_client, upstream, clock):
    c = await make_client()
    upstream.handlers["groq"] = lambda r: httpx.Response(429, headers={"retry-after": "30"})
    assert (await chat(c)).json()["model"] == "cerebras-llama3.1-8b"
    upstream.calls.clear()
    assert (await chat(c)).json()["model"] == "cerebras-llama3.1-8b"
    assert HOSTS["groq"] not in upstream.hosts()  # skipped, not hit again
    clock.now += 31
    upstream.handlers.pop("groq")
    assert (await chat(c)).json()["model"] == "groq-llama-3.3-70b"  # back after the cooldown


async def test_429_without_retry_after_uses_the_default_cooldown(make_client, upstream, clock):
    c = await make_client(PROVIDER_COOLDOWN_S="60")
    upstream.handlers["groq"] = lambda r: httpx.Response(429)
    await chat(c)
    clock.now += 59
    upstream.calls.clear()
    await chat(c)
    assert HOSTS["groq"] not in upstream.hosts()
    clock.now += 2
    upstream.calls.clear()
    await chat(c)
    assert HOSTS["groq"] in upstream.hosts()


async def test_repeated_5xx_opens_the_circuit_but_4xx_does_not(make_client, upstream, clock):
    c = await make_client(PROVIDER_FAILURE_THRESHOLD="2", PROVIDER_FAILURE_COOLDOWN_S="30")
    upstream.handlers["groq"] = lambda r: httpx.Response(400)
    for _ in range(3):
        await chat(c)
    upstream.calls.clear()
    await chat(c)
    assert HOSTS["groq"] in upstream.hosts()  # a bad-request reply is not the provider's fault
    upstream.handlers["groq"] = lambda r: httpx.Response(502)
    await chat(c)
    await chat(c)
    upstream.calls.clear()
    await chat(c)
    assert HOSTS["groq"] not in upstream.hosts()


async def test_explicit_model_in_cooldown_is_503_with_retry_after(make_client, upstream):
    c = await make_client()
    upstream.handlers["mistral"] = lambda r: httpx.Response(429, headers={"retry-after": "12"})
    await chat(c, model="mistral-small")
    r = await chat(c, model="mistral-small")
    assert r.status_code == 503 and r.json()["error"]["code"] == "providers_cooling_down"
    assert r.headers["retry-after"] == "12"


async def test_bad_provider_key_is_benched(make_client, upstream, clock):
    c = await make_client(PROVIDER_COOLDOWN_S="60")
    upstream.handlers["groq"] = lambda r: httpx.Response(401)
    await chat(c)
    clock.now += 500
    upstream.calls.clear()
    await chat(c)
    assert HOSTS["groq"] not in upstream.hosts()


# ---- /v1/models and /health --------------------------------------------------------------------------
async def test_models_lists_auto_and_configured_providers(make_client):
    c = await make_client(HF_API_KEY="")
    r = await c.get("/v1/models")
    ids = [m["id"] for m in r.json()["data"]]
    assert r.json()["object"] == "list" and ids[0] == "auto" and "groq-llama-3.3-70b" in ids
    assert "hf-qwen2.5-7b" not in ids and len(ids) == 9


async def test_models_requires_a_key(make_client):
    c = await make_client()
    c.headers.pop("Authorization")
    assert (await c.get("/v1/models")).status_code == 401


async def test_listing_models_needs_a_valid_key_but_counts_nothing(make_client):
    quota = FakeQuota({"user-key": 2, "spent-key": 0})
    c = await make_client(quota=quota)
    user = {"Authorization": "Bearer user-key"}
    for _ in range(5):  # OpenAI clients list models on start-up, often more than once
        assert (await c.get("/v1/models", headers=user)).status_code == 200
    assert quota.checked == [] and quota.verified == ["user-key"] * 5 and quota.keys["user-key"] == 2
    # a key over its daily limit is still a valid key: it can list models, only chat is refused
    assert (await c.get("/v1/models", headers={"x-api-key": "spent-key"})).status_code == 200
    assert (await chat(c, headers={"Authorization": "Bearer spent-key"})).status_code == 429
    # chat still counts
    assert (await chat(c, headers=user)).status_code == 200 and quota.keys["user-key"] == 1

    r = await c.get("/v1/models", headers={"Authorization": "Bearer nope"})
    assert r.status_code == 401 and r.json()["error"]["code"] == "invalid_api_key"
    r = await c.get("/v1/models", headers={"Authorization": ""})
    assert r.status_code == 401 and r.json()["error"]["code"] == "missing_api_key"
    assert (await c.get("/v1/models", headers={"Authorization": f"Bearer {MASTER}"})).status_code == 200
    assert "Bearer " + MASTER not in quota.verified and MASTER not in quota.verified  # never looked up


async def test_listing_models_with_the_database_down_is_a_503_not_a_401(make_client):
    c = await make_client(quota=FakeQuota(fail=True))
    r = await c.get("/v1/models", headers={"Authorization": "Bearer user-key"})
    assert r.status_code == 503 and r.json()["error"]["code"] == "key_service_unavailable"
    assert (await c.get("/v1/models", headers={"Authorization": f"Bearer {MASTER}"})).status_code == 200


async def test_health_public_and_admin_views(make_client):
    c = await make_client()
    c.headers.pop("Authorization")
    public = (await c.get("/health")).json()
    assert public["status"] == "ok" and public["providers_available"] == 9 and "providers" not in public
    admin = (await c.get("/health", headers={"Authorization": f"Bearer {MASTER}"})).json()
    assert admin["providers"]["groq-llama-3.3-70b"]["available"] is True


async def test_health_degraded_with_no_providers(make_client):
    from conftest import ALL_KEYS
    c = await make_client(env={k: "" for k in ALL_KEYS})
    assert (await c.get("/health")).json()["status"] == "degraded"
    r = await chat(c)
    assert r.status_code == 503 and r.json()["error"]["code"] == "no_providers"


@pytest.mark.parametrize("name, value", [("PUBLIC_DAILY_CAP", "lots"), ("PROVIDER_TIMEOUT_S", "-1")])
def test_bad_numeric_settings_fail_fast(name, value):
    from nexus_gateway.config import Settings
    with pytest.raises(ValueError, match=name):
        Settings.from_env({name: value})

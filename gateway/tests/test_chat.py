"""POST /v1/chat/completions: request forwarding, translation, failover, streaming and errors."""
import json

import httpx
import pytest
from conftest import HOSTS, openai_reply, sse_reply

USER = [{"role": "user", "content": "hi"}]


def boom(status=500, **headers):
    return lambda request: httpx.Response(status, json={"error": "secret-token-123 internal detail"}, headers=headers)


async def chat(client, **body):
    body.setdefault("messages", USER)
    return await client.post("/v1/chat/completions", json=body)


async def read_sse(resp):
    events = []
    async for line in resp.aiter_lines():
        if line.startswith("data: "):
            payload = line[6:]
            events.append(payload if payload == "[DONE]" else json.loads(payload))
    return events


# ---- non-streaming -----------------------------------------------------------------------------------
async def test_auto_returns_an_openai_completion_from_the_first_provider(make_client, upstream):
    c = await make_client()
    r = await chat(c, temperature=0.4, max_tokens=50, model="auto")
    assert r.status_code == 200
    body = r.json()
    assert body["object"] == "chat.completion" and body["id"].startswith("chatcmpl-")
    assert body["model"] == "groq-llama-3.3-70b" and r.headers["x-baalebos-provider"] == "groq-llama-3.3-70b"
    assert body["choices"][0]["message"]["content"] == "default-answer"
    assert body["usage"]["total_tokens"] == 5
    sent = upstream.bodies("groq")[0]
    assert sent == {"messages": USER, "temperature": 0.4, "max_tokens": 50, "model": "llama-3.3-70b-versatile"}
    assert upstream.calls[0].headers["authorization"] == "Bearer k1"


async def test_full_conversation_and_tools_are_forwarded_verbatim(make_client, upstream):
    c = await make_client()
    tools = [{"type": "function", "function": {"name": "get_time", "parameters": {"type": "object"}}}]
    messages = [{"role": "system", "content": "be terse"}, {"role": "user", "content": "time?"},
                {"role": "assistant", "content": None,
                 "tool_calls": [{"id": "t1", "type": "function", "function": {"name": "get_time", "arguments": "{}"}}]},
                {"role": "tool", "tool_call_id": "t1", "content": "12:00"}]
    upstream.handlers["groq"] = lambda r: openai_reply(None, tool_calls=[
        {"id": "t2", "type": "function", "function": {"name": "get_time", "arguments": "{}"}}])
    r = await chat(c, messages=messages, tools=tools, tool_choice="auto", unknown_field="dropped")
    assert r.status_code == 200
    assert r.json()["choices"][0]["message"]["tool_calls"][0]["id"] == "t2"
    sent = upstream.bodies("groq")[0]
    assert sent["messages"] == messages and sent["tools"] == tools and sent["tool_choice"] == "auto"
    assert "unknown_field" not in sent


async def test_failover_skips_failed_providers_and_reports_the_path(make_client, upstream):
    c = await make_client()
    upstream.handlers["groq"] = boom(500)
    upstream.handlers["cerebras"] = lambda r: (_ for _ in ()).throw(httpx.ConnectError("refused"))
    r = await chat(c)
    assert r.status_code == 200 and r.json()["model"] == "openrouter-llama3.3-70b-free"
    routing = r.json()["x_baalebos"]["routing"]
    assert [(x["model"], x["ok"]) for x in routing] == [
        ("groq-llama-3.3-70b", False), ("cerebras-llama3.1-8b", False), ("openrouter-llama3.3-70b-free", True)]
    assert "secret-token-123" not in r.text and "error" not in routing[0]


async def test_admin_debug_shows_provider_errors(make_client, upstream):
    c = await make_client()
    upstream.handlers["groq"] = boom(500)
    r = await chat(c, debug=True)
    assert "secret-token-123" in r.json()["x_baalebos"]["routing"][0]["error"]


async def test_all_providers_failing_is_a_502_in_openai_error_shape(make_client, upstream):
    c = await make_client()
    for name in HOSTS:
        upstream.handlers[name] = boom(503)
    r = await chat(c)
    assert r.status_code == 502
    assert r.json()["error"]["code"] == "all_providers_failed" and r.json()["error"]["type"] == "api_error"
    assert len(r.json()["x_baalebos"]["routing"]) == 9
    assert "secret-token-123" not in r.text


async def test_unconfigured_providers_are_never_called(make_client, upstream):
    c = await make_client(env={k: "" for k in ("GROQ_API_KEY", "CEREBRAS_API_KEY", "OPENROUTER_API_KEY",
                                               "GOOGLE_API_KEY")})
    r = await chat(c)
    assert r.json()["model"] == "mistral-small" and upstream.hosts() == [HOSTS["mistral"]]


async def test_explicit_model_and_alias(make_client, upstream):
    c = await make_client()
    r = await chat(c, model="mistral-small")
    assert r.json()["model"] == "mistral-small" and upstream.hosts() == [HOSTS["mistral"]]
    r = await chat(c, model="hf-mistral-7b")
    assert r.json()["model"] == "hf-qwen2.5-7b"
    assert upstream.bodies("hf")[0]["model"] == "Qwen/Qwen2.5-7B-Instruct"


async def test_explicit_model_does_not_fail_over(make_client, upstream):
    c = await make_client()
    upstream.handlers["mistral"] = boom(500)
    r = await chat(c, model="mistral-small")
    assert r.status_code == 502 and upstream.hosts() == [HOSTS["mistral"]]


async def test_models_list_sets_the_fallback_order(make_client, upstream):
    c = await make_client()
    upstream.handlers["github"] = boom(500)
    r = await chat(c, model="auto", models=["github-gpt-4o-mini", "cohere-command"])
    assert r.json()["model"] == "cohere-command"
    assert upstream.hosts() == [HOSTS["github"], HOSTS["cohere"]]


@pytest.mark.parametrize("model, status, code", [
    ("gpt-5-turbo-nonexistent", 404, "model_not_found"),
    (123, 400, "invalid_model"),
])
async def test_bad_model(make_client, model, status, code):
    c = await make_client()
    r = await chat(c, model=model)
    assert r.status_code == status and r.json()["error"]["code"] == code


async def test_known_but_unconfigured_model_is_503(make_client):
    c = await make_client(GROQ_API_KEY="")
    r = await chat(c, model="groq-llama-3.3-70b")
    assert r.status_code == 503 and r.json()["error"]["code"] == "model_not_configured"


async def test_model_overrides_from_env(make_client, upstream):
    c = await make_client(GROQ_MODEL="llama-4-new", GROQ_URL="https://api.groq.com/v2/chat")
    await chat(c)
    assert upstream.calls[0].url.path == "/v2/chat" and upstream.bodies("groq")[0]["model"] == "llama-4-new"


# ---- capability routing ------------------------------------------------------------------------------
async def test_tool_requests_skip_providers_without_tool_support(make_client, upstream):
    c = await make_client(env={k: "" for k in ("GROQ_API_KEY", "CEREBRAS_API_KEY", "OPENROUTER_API_KEY",
                                               "GOOGLE_API_KEY", "MISTRAL_API_KEY", "COHERE_API_KEY",
                                               "GITHUB_TOKEN")})
    r = await chat(c, model="auto", models=["sambanova-llama3.1-8b", "hf-qwen2.5-7b"],
                   tools=[{"type": "function", "function": {"name": "f"}}])
    assert r.status_code == 400 and r.json()["error"]["code"] == "unsupported_feature"
    assert upstream.calls == []


async def test_tool_request_to_an_incapable_model_is_400(make_client):
    c = await make_client()
    r = await chat(c, model="sambanova-llama3.1-8b", tools=[{"type": "function", "function": {"name": "f"}}])
    assert r.status_code == 400 and r.json()["error"]["code"] == "unsupported_feature"


async def test_tool_requests_in_auto_skip_incapable_providers(make_client, upstream):
    c = await make_client()
    upstream.handlers["github"] = boom(500)
    r = await chat(c, models=["github-gpt-4o-mini", "sambanova-llama3.1-8b", "hf-qwen2.5-7b", "mistral-small"],
                   tools=[{"type": "function", "function": {"name": "f"}}])
    assert r.json()["model"] == "mistral-small"
    assert upstream.hosts() == [HOSTS["github"], HOSTS["mistral"]]


async def test_capability_override_from_env(make_client):
    c = await make_client(COHERE_SUPPORTS_TOOLS="0")
    r = await c.get("/v1/models")
    cohere = next(m for m in r.json()["data"] if m["id"] == "cohere-command")
    assert cohere["x_baalebos"]["supports_tools"] is False


# ---- translation -------------------------------------------------------------------------------------
async def test_gemini_translation(make_client, upstream):
    c = await make_client()
    upstream.handlers["gemini"] = lambda r: httpx.Response(200, json={
        "candidates": [{"content": {"parts": [{"text": "{\"a\":"}, {"text": " 1}"}]}, "finishReason": "MAX_TOKENS"}],
        "usageMetadata": {"promptTokenCount": 7, "candidatesTokenCount": 3, "totalTokenCount": 10}})
    messages = [{"role": "system", "content": "sys"}, {"role": "user", "content": [{"type": "text", "text": "q"}]},
                {"role": "assistant", "content": "a"}, {"role": "user", "content": "q2"}]
    r = await chat(c, model="gemini-flash", messages=messages, temperature=3, max_tokens=9, stop="END",
                   response_format={"type": "json_object"})
    body = r.json()
    assert body["choices"][0]["message"]["content"] == '{"a": 1}'
    assert body["choices"][0]["finish_reason"] == "length" and body["usage"]["total_tokens"] == 10
    req = upstream.calls[0]
    assert req.url.path == "/v1beta/models/gemini-2.5-flash:generateContent" and req.headers["x-goog-api-key"] == "k4"
    sent = json.loads(req.content)
    assert sent["systemInstruction"] == {"parts": [{"text": "sys"}]}
    assert [x["role"] for x in sent["contents"]] == ["user", "model", "user"]
    assert sent["generationConfig"] == {"temperature": 2.0, "maxOutputTokens": 9, "stopSequences": ["END"],
                                        "responseMimeType": "application/json"}


async def test_cohere_translation_and_temperature_clamp(make_client, upstream):
    c = await make_client()
    upstream.handlers["cohere"] = lambda r: httpx.Response(200, json={
        "message": {"content": [{"type": "text", "text": "hi from cohere"}]}, "finish_reason": "COMPLETE",
        "usage": {"tokens": {"input_tokens": 4, "output_tokens": 6}}})
    r = await chat(c, model="cohere-command", temperature=1.7,
                   messages=[{"role": "developer", "content": "d"}, {"role": "user", "content": "u"}])
    assert r.json()["choices"][0]["message"]["content"] == "hi from cohere"
    assert r.json()["usage"] == {"prompt_tokens": 4, "completion_tokens": 6, "total_tokens": 10}
    sent = upstream.bodies("cohere")[0]
    assert sent["temperature"] == 1.0 and sent["messages"][0]["role"] == "system"


@pytest.mark.parametrize("reply", [
    httpx.Response(200, json={"choices": [{"message": {"content": ""}}]}),
    httpx.Response(200, json={"nope": True}),
    httpx.Response(200, text="not json"),
])
async def test_empty_or_malformed_provider_replies_fail_over(make_client, upstream, reply):
    c = await make_client()
    upstream.handlers["groq"] = lambda r: reply
    r = await chat(c)
    assert r.json()["model"] == "cerebras-llama3.1-8b"


# ---- streaming ---------------------------------------------------------------------------------------
async def test_streaming_proxies_sse_chunks(make_client, upstream):
    c = await make_client()
    upstream.handlers["groq"] = lambda r: sse_reply("Hel", "lo")
    async with c.stream("POST", "/v1/chat/completions",
                        json={"messages": USER, "stream": True, "stream_options": {"include_usage": True}}) as r:
        assert r.status_code == 200 and r.headers["content-type"].startswith("text/event-stream")
        events = await read_sse(r)
    assert events[-1] == "[DONE]"
    chunks = events[:-1]
    assert all(e["object"] == "chat.completion.chunk" and e["model"] == "groq-llama-3.3-70b" for e in chunks)
    assert len({e["id"] for e in chunks}) == 1
    text = "".join(e["choices"][0]["delta"].get("content", "") for e in chunks if e["choices"])
    assert text == "Hello"
    assert chunks[-1]["choices"] == [] and "usage" in chunks[-1]  # include_usage trailer
    assert upstream.bodies("groq")[0]["stream"] is True


async def test_streaming_fails_over_before_the_first_chunk(make_client, upstream):
    c = await make_client()
    upstream.handlers["groq"] = boom(429, **{"retry-after": "30"})
    upstream.handlers["cerebras"] = lambda r: sse_reply("from cerebras")
    async with c.stream("POST", "/v1/chat/completions", json={"messages": USER, "stream": True}) as r:
        assert r.headers["x-baalebos-provider"] == "cerebras-llama3.1-8b"
        events = await read_sse(r)
    assert "from cerebras" in json.dumps(events)


async def test_stream_error_after_first_chunk_ends_with_an_error_event(make_client, upstream):
    c = await make_client()
    body = ('data: {"choices":[{"index":0,"delta":{"content":"partial"}}]}\n\n'
            'data: {"error":{"message":"provider exploded"}}\n\n')
    upstream.handlers["groq"] = lambda r: httpx.Response(200, text=body)
    async with c.stream("POST", "/v1/chat/completions", json={"messages": USER, "stream": True}) as r:
        events = await read_sse(r)
    assert events[0]["choices"][0]["delta"]["content"] == "partial"
    assert events[1]["error"]["code"] == "upstream_stream_error" and events[-1] == "[DONE]"
    assert "exploded" not in json.dumps(events)
    assert len(upstream.calls) == 1  # no silent restart on another model mid-answer


async def test_streaming_with_every_provider_down_is_a_plain_json_502(make_client, upstream):
    c = await make_client()
    for name in HOSTS:
        upstream.handlers[name] = boom(500)
    r = await chat(c, stream=True)
    assert r.status_code == 502 and r.json()["error"]["code"] == "all_providers_failed"


# ---- validation --------------------------------------------------------------------------------------
@pytest.mark.parametrize("body, status, code", [
    ({"messages": []}, 400, "invalid_messages"),
    ({"messages": [{"role": "wizard", "content": "x"}]}, 400, "invalid_messages"),
    ({"messages": [{"role": "user"}]}, 400, "invalid_messages"),
    ({"messages": [{"role": "user", "content": 5}]}, 400, "invalid_messages"),
    ({"messages": USER, "stream": "yes"}, 400, "invalid_stream"),
    ({"messages": USER, "tools": {"a": 1}}, 400, "invalid_tools"),
    ({"messages": USER, "models": []}, 400, "invalid_models"),
    ([1, 2], 400, "invalid_request"),
])
async def test_request_validation(make_client, body, status, code):
    c = await make_client()
    r = await c.post("/v1/chat/completions", json=body)
    assert r.status_code == status and r.json()["error"]["code"] == code


async def test_input_and_body_limits(make_client):
    c = await make_client(MAX_INPUT_CHARS="10", MAX_BODY_BYTES="5000")
    r = await chat(c, messages=[{"role": "user", "content": "x" * 11}])
    assert r.status_code == 413 and r.json()["error"]["code"] == "input_too_long"
    r = await chat(c, messages=[{"role": "user", "content": "y" * 6000}])
    assert r.status_code == 413 and r.json()["error"]["code"] == "body_too_large"


async def test_invalid_json(make_client):
    c = await make_client()
    r = await c.post("/v1/chat/completions", content=b"{nope", headers={"content-type": "application/json"})
    assert r.status_code == 400 and r.json()["error"]["code"] == "invalid_json"


async def test_sensitive_content_warning(make_client):
    c = await make_client()
    r = await chat(c, messages=[{"role": "user", "content": "my BVN is 123"}])
    assert "sensitive" in r.json()["x_baalebos"]["warning"]

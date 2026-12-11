"""Gemini and Cohere translation: tool calls both ways, native streaming, and context-window routing."""
import json

import httpx
from conftest import HOSTS, cohere_sse, gemini_sse

from nexus_gateway.providers import gemini_schema

WEATHER = {"type": "function", "function": {
    "name": "get_weather", "description": "Weather for a city",
    "parameters": {"$schema": "http://json-schema.org/draft-07/schema#", "type": "object", "title": "Args",
                   "additionalProperties": False,
                   "properties": {"city": {"type": "string", "default": "Lagos"},
                                  "units": {"type": "string", "enum": ["c", "f"]}},
                   "required": ["city"]}}}
HISTORY = [
    {"role": "system", "content": "use tools"},
    {"role": "user", "content": "weather in Lagos and Abuja?"},
    {"role": "assistant", "content": None, "tool_calls": [
        {"id": "c1", "type": "function", "function": {"name": "get_weather", "arguments": '{"city": "Lagos"}'}},
        {"id": "c2", "type": "function", "function": {"name": "get_weather", "arguments": '{"city": "Abuja"}'}}]},
    {"role": "tool", "tool_call_id": "c1", "content": '{"temp": 31}'},
    {"role": "tool", "tool_call_id": "c2", "content": "sunny"},
]


async def chat(client, **body):
    return await client.post("/v1/chat/completions", json=body)


async def sse_events(client, **body):
    events = []
    async with client.stream("POST", "/v1/chat/completions", json={**body, "stream": True}) as r:
        assert r.status_code == 200, await r.aread()
        async for line in r.aiter_lines():
            if line.startswith("data: ") and line[6:] != "[DONE]":
                events.append(json.loads(line[6:]))
    return events


def joined_tool_calls(events):
    """Reassemble streamed tool_call deltas the way OpenAI clients do."""
    calls = {}
    for e in events:
        for ch in e.get("choices") or []:
            for tc in ch.get("delta", {}).get("tool_calls") or []:
                slot = calls.setdefault(tc["index"], {"id": None, "name": "", "arguments": ""})
                slot["id"] = tc.get("id") or slot["id"]
                fn = tc.get("function") or {}
                slot["name"] += fn.get("name") or ""
                slot["arguments"] += fn.get("arguments") or ""
    return [calls[i] for i in sorted(calls)]


# ---- Gemini ------------------------------------------------------------------------------------------
def test_gemini_schema_drops_unsupported_keywords_recursively():
    out = gemini_schema(WEATHER["function"]["parameters"])
    assert out == {"type": "object", "properties": {"city": {"type": "string"},
                                                    "units": {"type": "string", "enum": ["c", "f"]}},
                   "required": ["city"]}


async def test_gemini_tool_request_and_history_translation(make_client, upstream):
    c = await make_client()
    upstream.handlers["gemini"] = lambda r: httpx.Response(200, json={"candidates": [
        {"content": {"parts": [{"text": "Lagos 31C, Abuja sunny"}]}, "finishReason": "STOP"}]})
    r = await chat(c, model="gemini-flash", messages=HISTORY, tools=[WEATHER],
                   tool_choice={"type": "function", "function": {"name": "get_weather"}})
    assert r.status_code == 200 and r.json()["choices"][0]["message"]["content"] == "Lagos 31C, Abuja sunny"
    sent = upstream.bodies("gemini")[0]
    assert sent["tools"][0]["functionDeclarations"][0]["name"] == "get_weather"
    assert "$schema" not in json.dumps(sent["tools"])
    assert sent["toolConfig"] == {"functionCallingConfig": {"mode": "ANY", "allowedFunctionNames": ["get_weather"]}}
    assert [x["role"] for x in sent["contents"]] == ["user", "model", "user"]
    assert sent["contents"][1]["parts"] == [{"functionCall": {"name": "get_weather", "args": {"city": "Lagos"}}},
                                            {"functionCall": {"name": "get_weather", "args": {"city": "Abuja"}}}]
    # both tool results merged into one user turn, names recovered from the tool_call ids
    assert sent["contents"][2]["parts"] == [
        {"functionResponse": {"name": "get_weather", "response": {"temp": 31}}},
        {"functionResponse": {"name": "get_weather", "response": {"result": "sunny"}}}]


async def test_gemini_tool_choice_modes(make_client, upstream):
    c = await make_client()
    for choice, mode in (("none", "NONE"), ("required", "ANY"), ("auto", "AUTO")):
        upstream.calls.clear()
        await chat(c, model="gemini-flash", messages=[{"role": "user", "content": "x"}], tools=[WEATHER],
                   tool_choice=choice)
        assert upstream.bodies("gemini")[0]["toolConfig"] == {"functionCallingConfig": {"mode": mode}}


async def test_gemini_function_call_response_becomes_tool_calls(make_client, upstream):
    c = await make_client()
    upstream.handlers["gemini"] = lambda r: httpx.Response(200, json={"candidates": [{"content": {"parts": [
        {"functionCall": {"name": "get_weather", "args": {"city": "Lagos"}}}]}, "finishReason": "STOP"}]})
    r = await chat(c, model="gemini-flash", messages=[{"role": "user", "content": "x"}], tools=[WEATHER])
    choice = r.json()["choices"][0]
    assert choice["finish_reason"] == "tool_calls" and choice["message"]["content"] is None
    tc = choice["message"]["tool_calls"][0]
    assert tc["id"].startswith("call_") and tc["type"] == "function"
    assert tc["function"] == {"name": "get_weather", "arguments": '{"city": "Lagos"}'}


async def test_gemini_native_streaming(make_client, upstream):
    c = await make_client()
    upstream.handlers["gemini"] = lambda r: gemini_sse(
        {"text": "Hel"}, {"text": "lo"}, {"thought": True, "text": "(hidden reasoning)"}, finish="MAX_TOKENS",
        usage={"promptTokenCount": 2, "candidatesTokenCount": 3, "totalTokenCount": 5})
    events = await sse_events(c, model="gemini-flash", messages=[{"role": "user", "content": "x"}],
                              stream_options={"include_usage": True})
    req = upstream.calls[0]
    assert req.url.path.endswith(":streamGenerateContent") and req.url.params["alt"] == "sse"
    assert events[0]["choices"][0]["delta"] == {"role": "assistant", "content": "Hel"}
    text = "".join(e["choices"][0]["delta"].get("content", "") for e in events if e["choices"])
    assert text == "Hello"
    finish = [e["choices"][0]["finish_reason"] for e in events if e["choices"] and e["choices"][0]["finish_reason"]]
    assert finish == ["length"] and events[-1]["usage"]["total_tokens"] == 5


async def test_gemini_streamed_function_call(make_client, upstream):
    c = await make_client()
    upstream.handlers["gemini"] = lambda r: gemini_sse(
        {"functionCall": {"name": "get_weather", "args": {"city": "Lagos"}}})
    events = await sse_events(c, model="gemini-flash", messages=[{"role": "user", "content": "x"}], tools=[WEATHER])
    calls = joined_tool_calls(events)
    assert calls[0]["name"] == "get_weather" and json.loads(calls[0]["arguments"]) == {"city": "Lagos"}
    assert events[-1]["choices"][0]["finish_reason"] == "tool_calls"


async def test_gemini_empty_stream_fails_over(make_client, upstream):
    c = await make_client()
    upstream.handlers["gemini"] = lambda r: gemini_sse({"text": ""}, finish="SAFETY")
    events = await sse_events(c, models=["gemini-flash", "mistral-small"], messages=[{"role": "user", "content": "x"}])
    assert events[0]["model"] == "mistral-small"


# ---- Cohere ------------------------------------------------------------------------------------------
async def test_cohere_tool_request_and_history_translation(make_client, upstream):
    c = await make_client()
    r = await chat(c, model="cohere-command", messages=HISTORY, tools=[WEATHER], tool_choice="required")
    assert r.status_code == 200
    sent = upstream.bodies("cohere")[0]
    assert sent["tools"] == [{"type": "function", "function": {k: WEATHER["function"][k]
                                                               for k in ("name", "description", "parameters")}}]
    assert sent["tool_choice"] == "REQUIRED"
    assert sent["messages"][2] == {"role": "assistant", "tool_calls": HISTORY[2]["tool_calls"]}
    assert sent["messages"][3] == {"role": "tool", "tool_call_id": "c1", "content": '{"temp": 31}'}


async def test_cohere_forced_tool_offers_only_that_tool(make_client, upstream):
    c = await make_client()
    other = {"type": "function", "function": {"name": "other", "parameters": {"type": "object"}}}
    await chat(c, model="cohere-command", messages=[{"role": "user", "content": "x"}], tools=[WEATHER, other],
               tool_choice={"type": "function", "function": {"name": "other"}})
    sent = upstream.bodies("cohere")[0]
    assert [t["function"]["name"] for t in sent["tools"]] == ["other"] and sent["tool_choice"] == "REQUIRED"


async def test_cohere_tool_call_response(make_client, upstream):
    c = await make_client()
    upstream.handlers["cohere"] = lambda r: httpx.Response(200, json={
        "message": {"role": "assistant", "tool_plan": "I will look it up", "tool_calls": [
            {"id": "w1", "type": "function", "function": {"name": "get_weather", "arguments": '{"city":"Lagos"}'}}]},
        "finish_reason": "TOOL_CALL", "usage": {"billed_units": {"input_tokens": 5, "output_tokens": 7}}})
    r = await chat(c, model="cohere-command", messages=[{"role": "user", "content": "x"}], tools=[WEATHER])
    choice = r.json()["choices"][0]
    assert choice["finish_reason"] == "tool_calls"
    assert choice["message"]["tool_calls"][0]["function"]["arguments"] == '{"city":"Lagos"}'
    assert r.json()["usage"]["total_tokens"] == 12


async def test_cohere_native_streaming_text_and_tools(make_client, upstream):
    c = await make_client()
    upstream.handlers["cohere"] = lambda r: cohere_sse(
        ("content-delta", "Checking"), ("tool-call-start", "w1", "get_weather"),
        ("tool-call-delta", '{"city":'), ("tool-call-delta", '"Lagos"}'), finish="TOOL_CALL",
        usage={"tokens": {"input_tokens": 3, "output_tokens": 4}})
    events = await sse_events(c, model="cohere-command", messages=[{"role": "user", "content": "x"}], tools=[WEATHER],
                              stream_options={"include_usage": True})
    assert upstream.bodies("cohere")[0]["stream"] is True
    assert events[0]["choices"][0]["delta"] == {"role": "assistant", "content": "Checking"}
    assert joined_tool_calls(events) == [{"id": "w1", "name": "get_weather", "arguments": '{"city":"Lagos"}'}]
    assert [e["choices"][0]["finish_reason"] for e in events if e["choices"]][-1] == "tool_calls"
    assert events[-1]["usage"]["total_tokens"] == 7


async def test_cohere_empty_stream_fails_over(make_client, upstream):
    c = await make_client()
    upstream.handlers["cohere"] = lambda r: cohere_sse()
    events = await sse_events(c, models=["cohere-command", "mistral-small"],
                              messages=[{"role": "user", "content": "x"}])
    assert events[0]["model"] == "mistral-small"


# ---- context windows ---------------------------------------------------------------------------------
async def test_long_prompts_skip_small_context_providers(make_client, upstream):
    c = await make_client()
    big = "word " * 8000  # ~10k tokens: too big for Cerebras (8k) and GitHub Models (8k)
    upstream.handlers["groq"] = lambda r: httpx.Response(500)
    r = await chat(c, models=["groq-llama-3.3-70b", "cerebras-llama3.1-8b", "github-gpt-4o-mini", "mistral-small"],
                   messages=[{"role": "user", "content": big}])
    assert r.json()["model"] == "mistral-small"
    assert upstream.hosts() == [HOSTS["groq"], HOSTS["mistral"]]


async def test_max_tokens_counts_toward_the_window(make_client, upstream):
    c = await make_client()
    r = await chat(c, model="cerebras-llama3.1-8b", messages=[{"role": "user", "content": "hi"}], max_tokens=9000)
    assert r.status_code == 400 and r.json()["error"]["code"] == "context_length_exceeded"
    assert upstream.calls == []


async def test_context_window_override_from_env(make_client):
    c = await make_client(CEREBRAS_CONTEXT_TOKENS="65536")
    r = await chat(c, model="cerebras-llama3.1-8b", messages=[{"role": "user", "content": "hi"}], max_tokens=9000)
    assert r.status_code == 200


def test_bad_context_override_fails_fast():
    import pytest

    from nexus_gateway.providers import load_providers
    with pytest.raises(ValueError, match="GROQ_CONTEXT_TOKENS"):
        load_providers({"GROQ_API_KEY": "k", "GROQ_CONTEXT_TOKENS": "lots"})

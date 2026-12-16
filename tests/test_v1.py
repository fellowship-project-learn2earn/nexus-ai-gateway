"""The /v1/chat/completions protocol, streaming, and auto-detection between /v1 and the legacy API."""
import asyncio
import io
import json

import httpx
import pytest
import requests
from conftest import FakeResponse

import baalebos_ai.client as client_module
from baalebos_ai import (
    AsyncBaalebosAI,
    BaalebosAI,
    BaalebosConfigError,
    BaalebosConnectionError,
    BaalebosRateLimitError,
    BaalebosRequestError,
    BaalebosUnavailableError,
)
from baalebos_ai.cli import main
from baalebos_ai.client import split_url

API = "https://gw.test/webhook/baalebos-ai"
V1 = "https://gw.test/v1/chat/completions"
SIGNUP = "https://gw.test/webhook/baalebos-ai-signup"
N8N_404 = FakeResponse(404, {"code": 404, "message": "The requested webhook \"POST v1/chat/completions\" is not "
                                                     "registered."})


@pytest.fixture(autouse=True)
def auto_style(monkeypatch):
    monkeypatch.delenv("BAALEBOS_API_STYLE", raising=False)


def completion(text="hi there", model="groq-llama-3.3-70b", **extra):
    return FakeResponse(200, {
        "id": "chatcmpl-1", "object": "chat.completion", "model": model,
        "choices": [{"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
        "x_baalebos": {"provider": "Groq", "routing": [{"model": model, "ok": True}], **extra},
    })


def sse(*pieces, done=True, error=None):
    events = [{"choices": [{"index": 0, "delta": {"role": "assistant"}}]}]
    events += [{"choices": [{"index": 0, "delta": {"content": p}}]} for p in pieces]
    body = ": keep-alive\n\n" + "".join(f"data: {json.dumps(e)}\n\n" for e in events)
    if error:
        body += f"data: {json.dumps({'error': {'message': error, 'code': 'upstream_stream_error'}})}\n\n"
    if done:
        body += "data: [DONE]\n\n"
    return FakeResponse(200, text=body)


class Router:
    """Stands in for requests.post: answers by URL, each URL with its own script (last entry repeats)."""

    def __init__(self, routes):
        self.routes = {url: list(script) for url, script in routes.items()}
        self.calls = []

    def __call__(self, url, **kwargs):
        self.calls.append((url, kwargs))
        script = self.routes.get(url)
        if not script:
            raise AssertionError(f"unexpected request to {url}")
        step = script.pop(0) if len(script) > 1 else script[0]
        if isinstance(step, Exception):
            raise step
        return step

    @property
    def urls(self):
        return [c[0] for c in self.calls]

    def body(self, i=-1):
        return self.calls[i][1]["json"]


@pytest.fixture
def route(monkeypatch):
    def install(routes):
        router = Router(routes)
        monkeypatch.setattr(requests, "post", router)
        return router
    return install


# ---- URLs and configuration -------------------------------------------------------------------------
@pytest.mark.parametrize("url, base, legacy", [
    ("https://gw.test/webhook/baalebos-ai", "https://gw.test", "https://gw.test/webhook/baalebos-ai"),
    ("https://gw.test/webhook/baalebos-ai/", "https://gw.test", "https://gw.test/webhook/baalebos-ai"),
    ("https://gw.test", "https://gw.test", "https://gw.test/webhook/baalebos-ai"),
    ("https://gw.test/v1", "https://gw.test", "https://gw.test/webhook/baalebos-ai"),
    ("https://gw.test/ai/v1/", "https://gw.test/ai", "https://gw.test/ai/webhook/baalebos-ai"),
    ("https://gw.test/baalebos-ai", "https://gw.test", "https://gw.test/baalebos-ai"),
    ("http://localhost:5678/webhook/my-gateway", "http://localhost:5678", "http://localhost:5678/webhook/my-gateway"),
])
def test_split_url_accepts_legacy_urls_bare_origins_and_v1_bases(url, base, legacy):
    assert split_url(url) == (base, legacy)


def test_an_unknown_api_style_is_a_config_error(monkeypatch):
    with pytest.raises(BaalebosConfigError):
        BaalebosAI(API, "k", api_style="graphql")
    monkeypatch.setenv("BAALEBOS_API_STYLE", "soap")
    with pytest.raises(BaalebosConfigError):
        BaalebosAI(API, "k")


def test_prompt_and_messages_are_mutually_exclusive():
    client = BaalebosAI(API, "k", api_style="v1")
    with pytest.raises(BaalebosConfigError):
        client.chat("hi", messages=[{"role": "user", "content": "hi"}])
    with pytest.raises(BaalebosConfigError):
        client.chat()
    with pytest.raises(BaalebosConfigError):
        client.chat(messages=[])


# ---- /v1 requests ------------------------------------------------------------------------------------
def test_chat_posts_messages_to_v1_with_a_bearer_key(route):
    r = route({V1: [completion("42")]})
    client = BaalebosAI(API, "key-1")
    assert client.chat("what is 6x7", temperature=0.1) == "42"
    url, sent = r.calls[0]
    assert url == V1
    assert sent["headers"]["Authorization"] == "Bearer key-1" and "x-api-key" not in sent["headers"]
    assert sent["json"] == {"model": "auto", "messages": [{"role": "user", "content": "what is 6x7"}],
                            "temperature": 0.1}
    assert client.api_style == "v1"


def test_chat_raw_keeps_the_legacy_shape_and_adds_the_completion(route):
    route({V1: [completion("ok", warning="looks sensitive")]})
    raw = BaalebosAI(API, "k").chat_raw("hi")
    assert raw["success"] is True and raw["text"] == raw["output"] == "ok"
    assert raw["usedModel"] == "groq-llama-3.3-70b" and raw["provider"] == "Groq"
    assert raw["routingSummary"] == [{"model": "groq-llama-3.3-70b", "ok": True}]
    assert raw["usage"]["total_tokens"] == 5 and raw["warning"] == "looks sensitive"
    assert raw["completion"]["object"] == "chat.completion"


def test_legacy_modes_map_onto_v1_models(route):
    r = route({V1: [completion()], API: [FakeResponse(200, {"text": "all", "results": []})]})
    client = BaalebosAI(API, "k")
    client.chat("a", mode="manual", model="mistral-small")
    assert r.body()["model"] == "mistral-small" and "models" not in r.body()
    client.chat("b", mode="fallback", models=["groq-llama-3.3-70b", "cerebras-llama-3.1-8b"])
    assert r.body()["model"] == "auto" and r.body()["models"] == ["groq-llama-3.3-70b", "cerebras-llama-3.1-8b"]
    client.chat("c", mode="fast")  # unknown modes behave like auto
    assert r.body()["model"] == "auto"
    assert client.chat("d", mode="fanout") == "all"  # /v1 has no fanout: the legacy API serves it
    assert r.urls[-1] == API and r.body() == {"message": "d", "mode": "fanout", "temperature": 0.7}


def test_system_and_messages_become_a_conversation(route):
    r = route({V1: [completion()]})
    client = BaalebosAI(API, "k")
    client.chat("what is DNS?", system="answer in one line", temperature=None)
    assert r.body() == {"model": "auto", "messages": [{"role": "system", "content": "answer in one line"},
                                                      {"role": "user", "content": "what is DNS?"}]}
    convo = [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "hello"},
             {"role": "user", "content": "and again"}]
    client.chat(messages=convo, system="be brief")
    assert r.body()["messages"] == [{"role": "system", "content": "be brief"}] + convo


def test_on_the_legacy_api_a_conversation_is_flattened_into_one_prompt(route):
    r = route({API: [FakeResponse(200, {"text": "ok"})]})
    client = BaalebosAI(API, "k", api_style="legacy")
    client.chat("what is DNS?", system="answer in one line")
    assert r.body()["message"] == "answer in one line\n\nwhat is DNS?"
    client.chat(messages=[{"role": "user", "content": "hi"}, {"role": "assistant", "content": "hello"},
                          {"role": "user", "content": [{"type": "text", "text": "again"}]}])
    assert r.body()["message"] == "User: hi\n\nAssistant: hello\n\nUser: again"


def test_chat_json_sends_a_real_system_message_on_v1(route):
    r = route({V1: [completion('```json\n{"severity": "low"}\n```')]})
    assert BaalebosAI(API, "k").chat_json("triage this", "disk 80% full", ["severity"]) == {"severity": "low"}
    system, user = r.body()["messages"]
    assert system["role"] == "system" and system["content"].startswith("triage this")
    assert "ONLY the JSON object" in system["content"]
    assert user == {"role": "user", "content": "disk 80% full"} and r.body()["temperature"] == 0.2


@pytest.mark.parametrize("resp, error, needle", [
    (FakeResponse(429, {"error": {"message": "daily limit reached", "type": "rate_limit_error"}}),
     BaalebosRateLimitError, "daily limit reached"),
    (FakeResponse(404, {"error": {"message": "model 'nope' does not exist", "code": "model_not_found"}}),
     BaalebosRequestError, "does not exist"),
    (FakeResponse(400, {"error": {"message": "tool calling unsupported", "code": "unsupported_feature"}}),
     BaalebosRequestError, "tool calling"),
    (FakeResponse(503, {"error": {"message": "every selected provider is rate-limited"}}),
     BaalebosUnavailableError, "rate-limited"),
])
def test_openai_style_errors_map_to_the_sdk_exceptions(route, resp, error, needle):
    r = route({V1: [resp]})
    client = BaalebosAI(API, "k", max_retries=0)
    with pytest.raises(error, match=needle):
        client.chat("hi", model="nope")
    assert r.urls == [V1]  # a /v1 error object is never mistaken for a missing route
    assert client.api_style == "v1"


def test_v1_retries_gateway_errors_like_the_legacy_api(route, sleeps):
    r = route({V1: [FakeResponse(502, text="bad gateway"), completion("recovered")]})
    assert BaalebosAI(API, "k").chat("hi") == "recovered"
    assert r.urls == [V1, V1] and sleeps == [0.5]


def test_a_rejected_auto_registered_key_is_replaced_and_the_v1_call_retried(route):
    r = route({V1: [FakeResponse(401, {"error": {"message": "invalid api key"}}), completion("fresh")],
               SIGNUP: [FakeResponse(200, {"api_key": "new-key"}), FakeResponse(200, {"api_key": "newer-key"})]})
    client = BaalebosAI(API)
    assert client.chat("hi") == "fresh"
    assert r.urls == [SIGNUP, V1, SIGNUP, V1]
    assert r.calls[-1][1]["headers"]["Authorization"] == "Bearer newer-key"


# ---- auto-detection ------------------------------------------------------------------------------------
def test_auto_falls_back_to_the_legacy_api_where_there_is_no_v1(route, tmp_path):
    r = route({V1: [N8N_404], API: [FakeResponse(200, {"text": "from n8n", "usedModel": "groq-llama-3.3-70b"})]})
    client = BaalebosAI(API, "k")
    assert client.chat("hi", system="be brief") == "from n8n"
    assert r.urls == [V1, API] and r.body()["message"] == "be brief\n\nhi"
    assert client.api_style == "legacy"
    client.chat("again")
    assert r.urls == [V1, API, API]  # decided once per client

    cache = json.loads((tmp_path / "cfg" / "endpoints.json").read_text())
    assert cache["https://gw.test"]["style"] == "legacy"
    BaalebosAI(API, "k").chat("next run")
    assert r.urls[-1] == API and r.urls.count(V1) == 1  # a new client (the next CLI run) skips the probe


def test_the_fallback_is_rechecked_after_a_day(route, monkeypatch):
    r = route({V1: [N8N_404, completion("v1 now")], API: [FakeResponse(200, {"text": "n8n"})]})
    clock = [1_000_000.0]
    monkeypatch.setattr(client_module, "_now", lambda: clock[0])
    assert BaalebosAI(API, "k").chat("hi") == "n8n"
    clock[0] += 24 * 3600 + 1  # after the cut-over, clients move to /v1 on their own
    assert BaalebosAI(API, "k").chat("hi") == "v1 now"
    assert r.urls == [V1, API, V1]


def test_forcing_v1_never_falls_back(route):
    route({V1: [N8N_404]})
    with pytest.raises(BaalebosUnavailableError, match="not found"):
        BaalebosAI(API, "k", api_style="v1").chat("hi")


def test_a_bare_origin_works_against_either_backend(route):
    r = route({V1: [N8N_404], API: [FakeResponse(200, {"text": "ok"})]})
    assert BaalebosAI("https://gw.test", "k").chat("hi") == "ok"
    assert r.urls == [V1, API]


def test_the_1_0_x_positional_call_style_works_in_auto_mode(route):
    r = route({V1: [N8N_404], API: [FakeResponse(200, {"output": "ok"})]})
    assert BaalebosAI(API, "key").chat("hi", "fast", 0.2) == "ok"
    assert r.body() == {"message": "hi", "mode": "fast", "temperature": 0.2}
    assert r.calls[-1][1]["headers"]["x-api-key"] == "key"


# ---- streaming -----------------------------------------------------------------------------------------
def test_stream_yields_pieces_as_they_arrive(route):
    r = route({V1: [sse("Hel", "lo", " wörld")]})
    assert list(BaalebosAI(API, "k").stream("hi")) == ["Hel", "lo", " wörld"]
    assert r.body()["stream"] is True and r.calls[0][1]["stream"] is True


def test_a_mid_stream_failure_raises_after_the_partial_answer(route):
    route({V1: [sse("partial", error="the provider failed mid-response")]})
    got = []
    with pytest.raises(BaalebosUnavailableError, match="stopped part-way"):
        for piece in BaalebosAI(API, "k").stream("hi"):
            got.append(piece)
    assert got == ["partial"]


def test_a_stream_cut_off_before_done_is_reported(route):
    route({V1: [sse("half", done=False)]})
    with pytest.raises(BaalebosConnectionError, match="ended before"):
        list(BaalebosAI(API, "k").stream("hi"))


def test_stream_on_the_legacy_api_yields_the_whole_answer_once(route):
    route({V1: [N8N_404], API: [FakeResponse(200, {"text": "all at once"})]})
    assert list(BaalebosAI(API, "k").stream("hi")) == ["all at once"]


# ---- async ---------------------------------------------------------------------------------------------
def make_async(handler, **kwargs):
    seen = []

    def transport(request):
        seen.append(request)
        return handler(request)

    client = AsyncBaalebosAI(API, "k", _transport=httpx.MockTransport(transport), **kwargs)
    return client, seen


def test_async_chat_and_stream_on_v1():
    def handler(request):
        body = json.loads(request.content)
        assert request.url == V1 and request.headers["authorization"] == "Bearer k"
        if body.get("stream"):
            return httpx.Response(200, text=sse("a", "b").text, headers={"content-type": "text/event-stream"})
        return httpx.Response(200, json=completion("async ok")._body)

    async def go():
        async with make_async(handler)[0] as client:
            text = await client.chat("hi", system="s")
            pieces = [p async for p in client.stream("hi")]
            return text, pieces

    assert asyncio.run(go()) == ("async ok", ["a", "b"])


def test_async_auto_fallback_and_errors():
    def handler(request):
        if request.url.path == "/v1/chat/completions":
            return httpx.Response(404, json={"code": 404, "message": "webhook not registered"})
        return httpx.Response(200, json={"text": "legacy " + json.loads(request.content)["message"]})

    async def go():
        client, seen = make_async(handler)
        first = await client.chat("one")
        second = [p async for p in client.stream("two")]
        await client.aclose()
        return first, second, [r.url.path for r in seen], client.api_style

    assert asyncio.run(go()) == ("legacy one", ["legacy two"],
                                 ["/v1/chat/completions", "/webhook/baalebos-ai", "/webhook/baalebos-ai"], "legacy")


def test_async_stream_errors_and_retries(async_sleeps):
    calls = []

    def handler(request):
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(503, json={"error": {"message": "busy"}})
        return httpx.Response(200, text=sse("x", error="boom").text)

    async def go():
        client, _ = make_async(handler)
        got = []
        with pytest.raises(BaalebosUnavailableError, match="boom"):
            async for piece in client.stream("hi"):
                got.append(piece)
        await client.aclose()
        return got

    assert asyncio.run(go()) == ["x"] and len(calls) == 2 and async_sleeps == [0.5]


def test_async_v1_error_object_is_not_a_missing_route():
    def handler(request):
        return httpx.Response(404, json={"error": {"message": "unknown model", "code": "model_not_found"}})

    async def go():
        client, seen = make_async(handler)
        with pytest.raises(BaalebosRequestError):
            await client.chat("hi", model="nope")
        await client.aclose()
        return len(seen)

    assert asyncio.run(go()) == 1


# ---- CLI -----------------------------------------------------------------------------------------------
@pytest.fixture
def cli(monkeypatch, route):
    monkeypatch.setenv("BAALEBOS_API_URL", API)
    monkeypatch.setenv("BAALEBOS_API_KEY", "k")
    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    return route


def test_cli_streams_by_default_as_plain_text(cli, capsys):
    r = cli({V1: [sse("for", "ty-two")]})
    assert main(["-s", "one word", "what", "is", "6x7"]) == 0
    out = capsys.readouterr().out
    assert out == "\nforty-two\n\n" and "\x1b" not in out
    assert r.body()["messages"][0] == {"role": "system", "content": "one word"} and r.body()["stream"] is True


def test_cli_no_stream_and_raw(cli, capsys):
    r = cli({V1: [completion("whole")]})
    assert main(["--no-stream", "hi"]) == 0
    assert capsys.readouterr().out == "\nwhole\n\n" and "stream" not in r.body()
    assert main(["--raw", "hi"]) == 0
    assert json.loads(capsys.readouterr().out)["completion"]["object"] == "chat.completion"


def test_cli_api_flag_forces_the_legacy_api(cli, capsys):
    r = cli({API: [FakeResponse(200, {"text": "legacy"})]})
    assert main(["--api", "legacy", "hi"]) == 0
    assert "legacy" in capsys.readouterr().out and r.urls == [API]


def test_cli_keeps_the_partial_answer_when_the_stream_breaks(cli, capsys):
    cli({V1: [sse("so far", error="provider died")]})
    assert main(["hi"]) == 1
    captured = capsys.readouterr()
    assert captured.out == "\nso far\n\n" and "provider died" in captured.err


# ---- complete() and list_models(): the raw completion for agents ---------------------------------------
TOOLS = [{"type": "function", "function": {"name": "read_file", "parameters": {"type": "object"}}}]


def tool_call_completion():
    body = completion(None)._body
    body["choices"][0]["message"]["tool_calls"] = [
        {"id": "c1", "type": "function", "function": {"name": "read_file", "arguments": '{"path": "a.py"}'}}]
    body["choices"][0]["finish_reason"] = "tool_calls"
    return FakeResponse(200, body)


def test_complete_returns_the_raw_completion_with_tools(route):
    r = route({V1: [tool_call_completion()]})
    msgs = [{"role": "user", "content": "read a.py"}]
    out = BaalebosAI(API, "k").complete(msgs, tools=TOOLS, tool_choice="auto", temperature=0.2, max_tokens=100)
    assert out["choices"][0]["message"]["tool_calls"][0]["function"]["name"] == "read_file"
    assert r.body() == {"model": "auto", "messages": msgs, "tools": TOOLS, "tool_choice": "auto",
                        "temperature": 0.2, "max_tokens": 100}


def test_complete_rejects_unknown_options_and_empty_messages():
    client = BaalebosAI(API, "k", api_style="v1")
    with pytest.raises(BaalebosConfigError, match="frequency"):
        client.complete([{"role": "user", "content": "x"}], frequency=1)
    with pytest.raises(BaalebosConfigError):
        client.complete([])


def test_complete_needs_v1(route):
    with pytest.raises(BaalebosConfigError, match="/v1"):
        BaalebosAI(API, "k", api_style="legacy").complete([{"role": "user", "content": "x"}])
    route({V1: [N8N_404]})
    with pytest.raises(BaalebosConfigError, match="/v1"):
        BaalebosAI(API, "k").complete([{"role": "user", "content": "x"}])


def test_unsupported_feature_error_carries_its_code(route):
    route({V1: [FakeResponse(400, {"error": {"message": "no provider supports tools", "type": "invalid_request_error",
                                             "code": "unsupported_feature"}})]})
    with pytest.raises(BaalebosRequestError) as e:
        BaalebosAI(API, "k").complete([{"role": "user", "content": "x"}], tools=TOOLS)
    assert e.value.code == "unsupported_feature" and e.value.status_code == 400


def test_list_models(monkeypatch):
    calls = []

    def get(url, **kw):
        calls.append((url, kw))
        return FakeResponse(200, {"object": "list", "data": [{"id": "auto"}, {"id": "groq-llama-3.3-70b"}]})

    monkeypatch.setattr(requests, "get", get)
    assert [m["id"] for m in BaalebosAI(API, "k").list_models()] == ["auto", "groq-llama-3.3-70b"]
    assert calls[0][0] == "https://gw.test/v1/models"
    assert calls[0][1]["headers"] == {"Authorization": "Bearer k"}


def test_async_complete_and_list_models():
    def handler(request):
        if request.method == "GET":
            assert request.url == "https://gw.test/v1/models"
            return httpx.Response(200, json={"data": [{"id": "auto"}]})
        assert json.loads(request.content)["tools"] == TOOLS
        return httpx.Response(200, json=tool_call_completion()._body)

    async def go():
        async with make_async(handler)[0] as client:
            done = await client.complete([{"role": "user", "content": "x"}], tools=TOOLS)
            return done["choices"][0]["finish_reason"], await client.list_models()

    assert asyncio.run(go()) == ("tool_calls", [{"id": "auto"}])


def test_async_complete_needs_v1():
    async def go():
        async with make_async(lambda r: httpx.Response(500), api_style="legacy")[0] as client:
            await client.complete([{"role": "user", "content": "x"}])

    with pytest.raises(BaalebosConfigError):
        asyncio.run(go())

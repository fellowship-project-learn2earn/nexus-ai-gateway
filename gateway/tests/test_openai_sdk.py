"""Acceptance: the official OpenAI Python SDK works against the gateway unmodified."""
import openai
import pytest
from conftest import MASTER, sse_reply


@pytest.fixture
async def sdk(make_client):
    c = await make_client()
    import httpx
    http = httpx.AsyncClient(transport=httpx.ASGITransport(app=c.app), base_url="http://gw")
    client = openai.AsyncOpenAI(api_key=MASTER, base_url="http://gw/v1", http_client=http, max_retries=0)
    yield client
    await client.close()


async def test_sdk_chat_completion(sdk):
    resp = await sdk.chat.completions.create(model="auto", messages=[{"role": "user", "content": "hi"}])
    assert resp.choices[0].message.content == "default-answer"
    assert resp.model == "groq-llama-3.3-70b" and resp.usage.total_tokens == 5


async def test_sdk_streaming(sdk, upstream):
    upstream.handlers["groq"] = lambda r: sse_reply("str", "eam", "ed")
    stream = await sdk.chat.completions.create(model="auto", stream=True,
                                               messages=[{"role": "user", "content": "hi"}])
    text = "".join([c.choices[0].delta.content or "" async for c in stream if c.choices])
    assert text == "streamed"


async def test_sdk_models_and_typed_errors(sdk):
    models = await sdk.models.list()
    assert "auto" in [m.id for m in models.data]
    with pytest.raises(openai.NotFoundError):
        await sdk.chat.completions.create(model="no-such-model", messages=[{"role": "user", "content": "x"}])
    bad = sdk.with_options(api_key="wrong")
    with pytest.raises(openai.AuthenticationError):
        await bad.chat.completions.create(model="auto", messages=[{"role": "user", "content": "x"}])

"""Connection reuse: one HTTP pool per client instead of a new TCP + TLS handshake per request."""
import asyncio

import httpx
import requests
from conftest import Recorder

from baalebos_ai import AsyncBaalebosAI, BaalebosAI

API = "https://gw.test/webhook/baalebos-ai"


class SessionCounter:
    def __init__(self, monkeypatch):
        self.created = []
        self.closed = 0
        real_init, real_close = requests.Session.__init__, requests.Session.close
        counter = self

        def init(session, *a, **kw):
            real_init(session, *a, **kw)
            counter.created.append(session)

        def close(session):
            counter.closed += 1
            real_close(session)

        monkeypatch.setattr(requests.Session, "__init__", init)
        monkeypatch.setattr(requests.Session, "close", close)


def test_sync_client_reuses_one_session(monkeypatch, ok):
    sessions = SessionCounter(monkeypatch)
    rec = Recorder([ok("a"), ok("b")])
    monkeypatch.setattr(requests, "post", rec)
    c = BaalebosAI(api_url=API, api_key="k")
    assert sessions.created == []  # nothing is opened in the constructor
    assert c.chat("one") == "a" and c.chat("two") == "b"
    assert len(sessions.created) == 1 and len(rec.calls) == 2


def test_sync_context_manager_closes_and_client_stays_usable(monkeypatch, ok):
    sessions = SessionCounter(monkeypatch)
    monkeypatch.setattr(requests, "post", Recorder([ok("x")]))
    with BaalebosAI(api_url=API, api_key="k") as c:
        c.chat("hi")
    assert sessions.closed == 1
    c.chat("again")  # a closed client opens a fresh pool rather than failing
    assert len(sessions.created) == 2
    c.close()
    c.close()  # idempotent
    assert sessions.closed == 2


def test_async_client_reuses_one_http_client_within_a_loop():
    seen = []
    c = AsyncBaalebosAI(api_url=API, api_key="k",
                        _transport=httpx.MockTransport(lambda r: seen.append(r) or httpx.Response(200, json={"text": "x"})))

    async def two_calls():
        await c.chat("one")
        first = c._http
        await c.chat("two")
        await c.status()
        assert c._http is first and not first.is_closed
        return first

    first = asyncio.run(two_calls())
    assert len(seen) == 3

    async def close():
        await c.aclose()

    asyncio.run(close())
    assert first.is_closed and c._http is None


def test_async_client_gets_a_fresh_pool_in_a_new_event_loop():
    c = AsyncBaalebosAI(api_url=API, api_key="k",
                        _transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"text": "x"})))
    pools = []

    async def call():
        await c.chat("hi")
        pools.append(c._http)

    asyncio.run(call())
    asyncio.run(call())
    assert pools[0] is not pools[1]


def test_async_context_manager_closes_the_pool():
    async def main():
        async with AsyncBaalebosAI(api_url=API, api_key="k",
                                   _transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"text": "x"}))) as c:
            await c.chat("hi")
            pool = c._http
        return pool

    assert asyncio.run(main()).is_closed

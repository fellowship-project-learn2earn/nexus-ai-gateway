"""PostgresQuotaStore against a real Postgres, using the repository's own sql/*.sql.
Runs when TEST_DATABASE_URL is set (CI provides a postgres service); skipped otherwise."""
import hashlib
import os
import re

import pytest

from nexus_gateway.auth import PostgresQuotaStore
from nexus_gateway.config import DEFAULT_SQL_DIR

DSN = os.environ.get("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not DSN, reason="TEST_DATABASE_URL not set")


def sha(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


@pytest.fixture
async def pool():
    asyncpg = pytest.importorskip("asyncpg")
    pool = await asyncpg.create_pool(DSN, min_size=1, max_size=4)
    async with pool.acquire() as con:
        await con.execute("DROP TABLE IF EXISTS api_keys")
        await con.execute((DEFAULT_SQL_DIR / "schema.sql").read_text())
        await con.execute("INSERT INTO api_keys (api_key, daily_limit) VALUES ('k-a', 2), ('k-b', 100)")
        await con.execute("INSERT INTO api_keys (api_key, daily_limit, is_team) VALUES ('team', 100, TRUE)")
    yield pool
    await pool.close()


async def test_per_key_limit_unknown_keys_and_counters(pool):
    store = PostgresQuotaStore(pool, DEFAULT_SQL_DIR, public_daily_cap=1000)
    assert await store.check("k-a") == (True, True)
    assert await store.check("k-a") == (True, True)
    assert await store.check("k-a") == (False, True)  # -> 429
    assert await store.check("nope") == (False, False)  # -> 401
    assert await store.check("x' OR '1'='1") == (False, False)
    row = await pool.fetchrow("SELECT daily_request_count, total_request_count FROM api_keys WHERE api_key_hash=$1",
                              sha("k-a"))
    assert tuple(row) == (2, 2)


async def test_global_public_cap_and_team_bypass(pool):
    store = PostgresQuotaStore(pool, DEFAULT_SQL_DIR, public_daily_cap=3)
    results = [(await store.check(k))[0] for k in ("k-a", "k-b", "k-b", "k-b")]
    assert results == [True, True, True, False]
    assert await store.check("team") == (True, True)


async def test_signup_mints_keys_with_a_per_network_limit(pool):
    store = PostgresQuotaStore(pool, DEFAULT_SQL_DIR, public_daily_cap=1000)
    first = await store.create_key("203.0.113.7", 2, "salt")
    second = await store.create_key("203.0.113.7", 2, "salt")
    assert first and second and first != second
    assert re.fullmatch(r"blb_[0-9a-f]{8}_[0-9a-f]{64}", first)
    assert await store.create_key("203.0.113.7", 2, "salt") is None  # third from the same network today
    assert await store.create_key("198.51.100.1", 2, "salt")  # another network is unaffected
    assert await store.check(first) == (True, True)
    row = await pool.fetchrow("SELECT api_key, key_prefix, signup_ip_hash FROM api_keys WHERE api_key_hash=$1",
                              sha(first))
    assert row["api_key"] is None and row["key_prefix"] == first[:12]  # the key itself is never stored
    assert row["signup_ip_hash"] and "203.0.113.7" not in row["signup_ip_hash"]  # only a salted hash of the IP


async def test_scrub_removes_plaintext_and_every_key_keeps_working(pool):
    store = PostgresQuotaStore(pool, DEFAULT_SQL_DIR, public_daily_cap=1000)
    minted = await store.create_key("203.0.113.9", 5, "salt")
    async with pool.acquire() as con:
        await con.execute((DEFAULT_SQL_DIR / "scrub_plaintext_keys.sql").read_text())
    assert await pool.fetchval("SELECT COUNT(*) FROM api_keys WHERE api_key IS NOT NULL") == 0
    assert await store.check("k-b") == (True, True)  # issued as plaintext before hashing
    assert await store.check(minted) == (True, True)
    await pool.execute("INSERT INTO api_keys (api_key, label) VALUES ('admin-added', 'x')")
    assert await pool.fetchval("SELECT api_key FROM api_keys WHERE label='x'") is None
    assert await store.check("admin-added") == (True, True)


async def test_end_to_end_through_the_app(pool, upstream):
    """The real app, with a database key, a real asyncpg pool and DATABASE_URL wiring."""
    import httpx

    from nexus_gateway.app import create_app
    from nexus_gateway.config import Settings

    settings = Settings.from_env({"GROQ_API_KEY": "k", "DATABASE_URL": DSN, "GATEWAY_API_KEY": "m"})
    app = create_app(settings, http_client=httpx.AsyncClient(transport=httpx.MockTransport(upstream)))
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gw") as c:
            body = {"messages": [{"role": "user", "content": "hi"}]}
            ok = [(await c.post("/v1/chat/completions", json=body, headers={"Authorization": "Bearer k-a"})).status_code
                  for _ in range(3)]
            assert ok == [200, 200, 429]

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


async def test_key_check_without_counting(pool):
    store = PostgresQuotaStore(pool, DEFAULT_SQL_DIR, public_daily_cap=1000)
    before = await pool.fetchrow("SELECT daily_request_count, total_request_count FROM api_keys WHERE api_key_hash=$1",
                                 sha("k-a"))
    assert await store.known("k-a") is True
    assert await store.known("nope") is False
    assert await store.known("x' OR '1'='1") is False
    assert await store.known(sha("k-a")) is False  # the stored hash is not a key
    after = await pool.fetchrow("SELECT daily_request_count, total_request_count FROM api_keys WHERE api_key_hash=$1",
                                sha("k-a"))
    assert tuple(after) == tuple(before)
    assert await counters(pool) == (0, 0)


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
            # listing models still works for that key, and counts nothing
            assert (await c.get("/v1/models", headers={"Authorization": "Bearer k-a"})).status_code == 200
            assert (await c.get("/v1/models", headers={"Authorization": "Bearer k-b"})).status_code == 200
            assert await pool.fetchval("SELECT daily_request_count FROM api_keys WHERE api_key_hash=$1",
                                       sha("k-b")) == 0


# ---- the global-cap counter (public_usage) under load ------------------------------------------------------------


async def counters(pool):
    legacy = await pool.fetchval("SELECT COALESCE(SUM(daily_request_count),0) FROM api_keys "
                                 "WHERE last_request_date = CURRENT_DATE AND NOT is_team")
    counter = await pool.fetchval("SELECT COALESCE(SUM(used),0) FROM public_usage WHERE day = CURRENT_DATE")
    return legacy, counter


async def test_fifty_concurrent_requests_on_different_keys_are_all_counted(pool):
    import asyncio

    import asyncpg

    await pool.execute("INSERT INTO api_keys (api_key, daily_limit) "
                       "SELECT 'burst-' || g, 10 FROM generate_series(1, 50) g")
    big = await asyncpg.create_pool(DSN, min_size=50, max_size=50)
    try:
        store = PostgresQuotaStore(big, DEFAULT_SQL_DIR, public_daily_cap=100_000)
        results = await asyncio.gather(*(store.check(f"burst-{i}") for i in range(1, 51)))
    finally:
        await big.close()
    assert results == [(True, True)] * 50
    assert await counters(pool) == (50, 50)


async def test_fifty_concurrent_requests_on_one_key_never_exceed_its_limit(pool):
    import asyncio

    import asyncpg

    await pool.execute("INSERT INTO api_keys (api_key, daily_limit) VALUES ('hot', 20)")
    big = await asyncpg.create_pool(DSN, min_size=50, max_size=50)
    try:
        store = PostgresQuotaStore(big, DEFAULT_SQL_DIR, public_daily_cap=100_000)
        results = await asyncio.gather(*(store.check("hot") for _ in range(50)))
    finally:
        await big.close()
    assert results.count((True, True)) == 20 and results.count((False, True)) == 30
    assert await counters(pool) == (20, 20)


async def test_requests_on_different_keys_do_not_wait_on_each_other(pool):
    import asyncpg

    sql = (DEFAULT_SQL_DIR / "check_key_and_quota.sql").read_text()
    await pool.execute("INSERT INTO api_keys (api_key) VALUES ('first'), ('second')")
    ids = {r["api_key_hash"]: r["id"] for r in await pool.fetch("SELECT id, api_key_hash FROM api_keys")}
    assert ids[sha("first")] % 64 != ids[sha("second")] % 64  # different counter shards
    holder, other = await asyncpg.connect(DSN), await asyncpg.connect(DSN)
    try:
        tx = holder.transaction()
        await tx.start()
        assert (await holder.fetchrow(sql, "first", 1000))["allowed"] == 1  # holds 'first' until the transaction ends
        await other.execute("SET lock_timeout = '300ms'")
        assert (await other.fetchrow(sql, "second", 1000))["allowed"] == 1  # no wait on api_keys or public_usage
        with pytest.raises(asyncpg.exceptions.LockNotAvailableError):  # the same key does wait: the probe works
            await other.fetchrow(sql, "first", 1000)
        await tx.rollback()
    finally:
        await holder.close()
        await other.close()


def _plan_nodes(node):
    yield node
    for child in node.get("Plans", []):
        yield from _plan_nodes(child)


async def test_quota_check_cost_does_not_grow_with_the_number_of_keys(pool):
    import json

    await pool.execute("INSERT INTO api_keys (api_key, daily_limit, daily_request_count) "
                       "SELECT 'many-' || g, 1000, 3 FROM generate_series(1, 20000) g")
    await pool.execute("ANALYZE api_keys")
    async with pool.acquire() as con:
        sql = (DEFAULT_SQL_DIR / "check_key_and_quota.sql").read_text().rstrip().rstrip(";")
        await con.execute(f"PREPARE quota(text, bigint) AS {sql}")
        raw = await con.fetchval("EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) EXECUTE quota('k-b', 1000000)")
        await con.execute("DEALLOCATE quota")
    plan = (json.loads(raw) if isinstance(raw, str) else raw)[0]["Plan"]
    reads = [n for n in _plan_nodes(plan) if n.get("Relation Name") == "api_keys" and n["Node Type"] != "ModifyTable"]
    # api_keys is only ever reached through the hash index: no scan of today's rows, whatever the key count
    assert reads and all(n["Node Type"] in ("Index Scan", "Index Only Scan")
                         and n["Index Name"] == "idx_api_keys_hash" and n["Actual Rows"] <= 1
                         for n in reads), [(n["Node Type"], n.get("Index Name")) for n in reads]
    on_usage = [n for n in _plan_nodes(plan)
                if n.get("Relation Name") == "public_usage" and n["Node Type"] != "ModifyTable"]
    assert on_usage and all(n["Actual Rows"] <= 64 for n in on_usage)
    assert await counters(pool) == (60_001, 60_001)


async def test_an_outdated_schema_is_reported_not_just_a_503(pool, upstream, caplog):
    """The gateway deployed before sql/schema.sql was run: say so at start-up and on the admin /health."""
    import logging

    import httpx

    from nexus_gateway.app import create_app
    from nexus_gateway.config import Settings

    store = PostgresQuotaStore(pool, DEFAULT_SQL_DIR, public_daily_cap=1000)
    assert await store.diagnose() == "ok"
    await pool.execute("DROP TABLE public_usage")  # the database as it was before this release's schema
    assert await store.diagnose() == "schema_outdated"

    settings = Settings.from_env({"GROQ_API_KEY": "k", "DATABASE_URL": DSN, "GATEWAY_API_KEY": "m"})
    app = create_app(settings, http_client=httpx.AsyncClient(transport=httpx.MockTransport(upstream)))
    with caplog.at_level(logging.ERROR):
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://gw") as c:
                health = (await c.get("/health", headers={"Authorization": "Bearer m"})).json()
                assert health["database"] == "schema_outdated"
                body = {"messages": [{"role": "user", "content": "hi"}]}
                r = await c.post("/v1/chat/completions", json=body, headers={"Authorization": "Bearer k-a"})
                assert r.status_code == 503
    assert "run sql/schema.sql" in caplog.text
    async with pool.acquire() as con:  # and running it fixes everything
        await con.execute((DEFAULT_SQL_DIR / "schema.sql").read_text())
    assert await store.diagnose() == "ok" and await store.check("k-a") == (True, True)

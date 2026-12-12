"""Authentication and per-key daily quotas.

Keys are accepted as `Authorization: Bearer <key>` (what OpenAI SDKs send) or `x-api-key: <key>` (what the
Baalebos SDK sends). The master key (GATEWAY_API_KEY) is compared in constant time and never touches the
database, so admin traffic survives a database outage. Every other key goes through the database:

- authorize() is for requests to a provider (chat). It runs sql/check_key_and_quota.sql, the same statement the
  n8n gateway runs, so both gateways share keys, limits and counters during the migration. One request counts
  once, however many providers it fails over between.
- authenticate() is for endpoints that only need a valid key (GET /v1/models). It runs sql/check_key.sql, which
  counts nothing, so OpenAI clients that list models on start-up don't use up quota.
"""
from __future__ import annotations

import hashlib
import hmac
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Optional, Protocol

from .errors import APIError


@dataclass(frozen=True)
class Principal:
    is_master: bool


class QuotaStore(Protocol):
    async def check(self, api_key: str) -> tuple[bool, bool]:
        """Count one request for this key if allowed. Returns (allowed, known)."""

    async def known(self, api_key: str) -> bool:
        """Is this a valid key? Counts nothing."""

    async def create_key(self, client_ip: str, max_per_day: int, salt: str) -> Optional[str]:
        """Mint a key for this network, or None if it already had max_per_day keys in 24 hours."""

    async def diagnose(self) -> str:
        """The key store's state: "ok", "unreachable" or "schema_outdated"."""


# Every column and table the SQL in sql/ relies on. Missing ones mean sql/schema.sql has not been run on this
# database since an upgrade, and every keyed request would fail.
_SCHEMA_PROBES = (
    "SELECT api_key_hash, key_prefix, is_team, daily_limit, daily_request_count, last_request_date, signup_ip_hash "
    "FROM api_keys LIMIT 0",
    "SELECT day, shard, used FROM public_usage LIMIT 0",
)
_UNDEFINED_TABLE_OR_COLUMN = ("42P01", "42703")


class PostgresQuotaStore:
    def __init__(self, pool, sql_dir: Path, public_daily_cap: int):
        self.pool = pool
        self.sql = (sql_dir / "check_key_and_quota.sql").read_text(encoding="utf-8")
        self.known_sql = (sql_dir / "check_key.sql").read_text(encoding="utf-8")
        self.create_sql = (sql_dir / "create_key.sql").read_text(encoding="utf-8")
        self.public_daily_cap = public_daily_cap

    async def check(self, api_key: str) -> tuple[bool, bool]:
        row = await self.pool.fetchrow(self.sql, api_key, self.public_daily_cap)
        return bool(row["allowed"]), bool(row["known"])

    async def known(self, api_key: str) -> bool:
        return bool(await self.pool.fetchval(self.known_sql, api_key))

    async def diagnose(self) -> str:
        try:
            async with self.pool.acquire() as con:
                for probe in _SCHEMA_PROBES:
                    await con.execute(probe)
        except Exception as exc:
            if getattr(exc, "sqlstate", None) in _UNDEFINED_TABLE_OR_COLUMN:
                return "schema_outdated"
            return "unreachable"
        return "ok"

    async def create_key(self, client_ip: str, max_per_day: int, salt: str) -> Optional[str]:
        row = await self.pool.fetchrow(self.create_sql, client_ip, max_per_day, salt)
        return row["api_key"]


def presented_key(headers: Mapping[str, str]) -> str:
    auth = headers.get("authorization", "")
    if auth[:7].lower() == "bearer ":
        return auth[7:].strip()
    return headers.get("x-api-key", "").strip()


def _is_master(presented: str, master: str) -> bool:
    if not presented or not master:
        return False
    # Fixed-length digests, so the comparison leaks neither content nor length.
    digest = lambda v: hashlib.sha256(v.encode("utf-8")).digest()  # noqa: E731
    return hmac.compare_digest(digest(presented), digest(master))


class Authenticator:
    def __init__(self, master_key: str, quota: Optional[QuotaStore]):
        self.master_key = master_key
        self.quota = quota

    def is_master(self, headers: Mapping[str, str]) -> bool:
        return _is_master(presented_key(headers), self.master_key)

    def _screen(self, headers: Mapping[str, str]) -> tuple:
        """(key, principal): the principal when the request is settled without the database (the master key),
        otherwise None and the key to look up. Raises 401 for a missing key, or when there is no key store."""
        key = presented_key(headers)
        if not key:
            raise APIError(401, "missing_api_key",
                           "missing API key: send 'Authorization: Bearer <key>' or 'x-api-key: <key>'")
        if _is_master(key, self.master_key):
            return key, Principal(is_master=True)
        if self.quota is None:
            raise APIError(401, "invalid_api_key", "invalid API key")
        return key, None

    async def authenticate(self, headers: Mapping[str, str]) -> Principal:
        """A valid key, counting nothing. A key over its daily limit still passes: it is still a valid key."""
        key, principal = self._screen(headers)
        if principal:
            return principal
        try:
            known = await self.quota.known(key)
        except Exception as exc:
            raise _key_service_down() from exc
        if not known:
            raise APIError(401, "invalid_api_key", "invalid API key")
        return Principal(is_master=False)

    async def authorize(self, headers: Mapping[str, str]) -> Principal:
        """A valid key with quota left, counting this request against it."""
        key, principal = self._screen(headers)
        if principal:
            return principal
        try:
            allowed, known = await self.quota.check(key)
        except Exception as exc:
            raise _key_service_down() from exc
        if allowed:
            return Principal(is_master=False)
        if known:
            raise APIError(429, "daily_limit_reached", "daily request limit reached; it resets at 00:00 UTC")
        raise APIError(401, "invalid_api_key", "invalid API key")


def _key_service_down() -> APIError:
    # database down or misconfigured: fail closed, but say it's temporary
    return APIError(503, "key_service_unavailable", "key service temporarily unavailable, please retry shortly")

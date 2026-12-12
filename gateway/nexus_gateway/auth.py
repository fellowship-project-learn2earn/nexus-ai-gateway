"""Authentication and per-key daily quotas.

Keys are accepted as `Authorization: Bearer <key>` (what OpenAI SDKs send) or `x-api-key: <key>` (what the
Baalebos SDK sends). The master key (GATEWAY_API_KEY) is compared in constant time and never touches the
database, so admin traffic survives a database outage. Every other key goes through
sql/check_key_and_quota.sql, the same statement the n8n gateway runs, so both gateways share keys, limits and
counters during the migration. One request counts once, however many providers it fails over between.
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

    async def create_key(self, client_ip: str, max_per_day: int, salt: str) -> Optional[str]:
        """Mint a key for this network, or None if it already had max_per_day keys in 24 hours."""


class PostgresQuotaStore:
    def __init__(self, pool, sql_dir: Path, public_daily_cap: int):
        self.pool = pool
        self.sql = (sql_dir / "check_key_and_quota.sql").read_text(encoding="utf-8")
        self.create_sql = (sql_dir / "create_key.sql").read_text(encoding="utf-8")
        self.public_daily_cap = public_daily_cap

    async def check(self, api_key: str) -> tuple[bool, bool]:
        row = await self.pool.fetchrow(self.sql, api_key, self.public_daily_cap)
        return bool(row["allowed"]), bool(row["known"])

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

    async def authorize(self, headers: Mapping[str, str]) -> Principal:
        key = presented_key(headers)
        if not key:
            raise APIError(401, "missing_api_key",
                           "missing API key: send 'Authorization: Bearer <key>' or 'x-api-key: <key>'")
        if _is_master(key, self.master_key):
            return Principal(is_master=True)
        if self.quota is None:
            raise APIError(401, "invalid_api_key", "invalid API key")
        try:
            allowed, known = await self.quota.check(key)
        except Exception as exc:  # database down or misconfigured: fail closed, but say it's temporary
            raise APIError(503, "key_service_unavailable",
                           "key service temporarily unavailable, please retry shortly") from exc
        if allowed:
            return Principal(is_master=False)
        if known:
            raise APIError(429, "daily_limit_reached", "daily request limit reached; it resets at 00:00 UTC")
        raise APIError(401, "invalid_api_key", "invalid API key")

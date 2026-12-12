"""Runtime settings, read from the environment. Variable names match the n8n gateway's where they overlap,
so one .env drives both during the migration."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping, Optional, Tuple

DEFAULT_SQL_DIR = Path(__file__).resolve().parents[2] / "sql"


def _num(env: Mapping[str, str], name: str, default: float) -> float:
    raw = (env.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be a number (got {raw!r})") from exc
    if value < 0:
        raise ValueError(f"{name} must not be negative (got {raw!r})")
    return value


@dataclass(frozen=True)
class Settings:
    env: Mapping[str, str] = field(repr=False)
    master_key: str = field(repr=False)
    database_url: Optional[str] = field(repr=False)
    sql_dir: Path
    public_daily_cap: int
    provider_timeout_s: float
    deadline_s: float
    max_input_chars: int
    max_body_bytes: int
    cooldown_s: float
    failure_threshold: int
    failure_cooldown_s: float
    signups_per_ip_per_day: int
    ip_hash_salt: str = field(repr=False)
    cors_allow_origins: Tuple[str, ...] = ("*",)

    @classmethod
    def from_env(cls, env: Optional[Mapping[str, str]] = None) -> "Settings":
        env = dict(os.environ if env is None else env)
        return cls(
            env=env,
            master_key=(env.get("GATEWAY_API_KEY") or "").strip(),
            database_url=(env.get("DATABASE_URL") or "").strip() or None,
            sql_dir=Path(env.get("SQL_DIR") or DEFAULT_SQL_DIR),
            public_daily_cap=int(_num(env, "PUBLIC_DAILY_CAP", 5000)),
            provider_timeout_s=_num(env, "PROVIDER_TIMEOUT_S", 30),
            deadline_s=_deadline_s(env),
            # The n8n gateway capped a single prompt at 8,000 characters. Conversations, files and tool
            # output need far more; the provider's own context limit is the real ceiling.
            max_input_chars=int(_num(env, "MAX_INPUT_CHARS", 200_000)),
            max_body_bytes=int(_num(env, "MAX_BODY_BYTES", 2_000_000)),
            cooldown_s=_num(env, "PROVIDER_COOLDOWN_S", 60),
            failure_threshold=max(1, int(_num(env, "PROVIDER_FAILURE_THRESHOLD", 3))),
            failure_cooldown_s=_num(env, "PROVIDER_FAILURE_COOLDOWN_S", 30),
            signups_per_ip_per_day=int(_num(env, "SIGNUPS_PER_IP_PER_DAY", 10)),
            # Same default as the n8n signup workflow, so both gateways hash an IP into the same bucket.
            ip_hash_salt=env.get("IP_HASH_SALT") or "baalebos",
            cors_allow_origins=_origins(env.get("CORS_ALLOW_ORIGINS")),
        )


def _deadline_s(env: Mapping[str, str]) -> float:
    """GATEWAY_DEADLINE_S, or the n8n gateway's GATEWAY_DEADLINE_MS, so an existing .env carries over."""
    if (env.get("GATEWAY_DEADLINE_S") or "").strip():
        return _num(env, "GATEWAY_DEADLINE_S", 60)
    if (env.get("GATEWAY_DEADLINE_MS") or "").strip():
        return _num(env, "GATEWAY_DEADLINE_MS", 60_000) / 1000
    return 60.0


def _origins(raw: Optional[str]) -> Tuple[str, ...]:
    """CORS_ALLOW_ORIGINS: comma-separated origins, "*" (the default, as n8n's webhooks allow) or "" for none."""
    if raw is None:
        return ("*",)
    return tuple(o.strip() for o in raw.split(",") if o.strip())

"""Per-provider health: circuit breaking and latency tracking, in process memory.

- 429: the provider is skipped for its Retry-After (or PROVIDER_COOLDOWN_S), instead of being hit again on
  the very next request.
- 401/403: the key is wrong or revoked; skipped for 10x the cooldown so it doesn't burn every request's budget.
- Network errors, timeouts and 5xx: after PROVIDER_FAILURE_THRESHOLD in a row, skipped for
  PROVIDER_FAILURE_COOLDOWN_S.
- Other 4xx (the request didn't suit this provider): not the provider's fault; no penalty.

State is per process. With several replicas each learns independently, which is acceptable for cooldowns
measured in seconds; shared state (Redis) is on the roadmap.
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Callable, Dict, Optional

from .errors import UpstreamError

EWMA_ALPHA = 0.2


@dataclass
class _State:
    open_until: float = 0.0
    consecutive_failures: int = 0
    ewma_latency_ms: Optional[float] = None
    successes: int = 0
    failures: int = 0
    last_status: Optional[int] = None


class Breaker:
    def __init__(self, cooldown_s: float, failure_threshold: int, failure_cooldown_s: float,
                 clock: Callable[[], float] = time.monotonic):
        self.cooldown_s = cooldown_s
        self.failure_threshold = failure_threshold
        self.failure_cooldown_s = failure_cooldown_s
        self.clock = clock
        self._state: Dict[str, _State] = {}

    def _s(self, pid: str) -> _State:
        return self._state.setdefault(pid, _State())

    def retry_in(self, pid: str) -> float:
        return max(0.0, self._s(pid).open_until - self.clock())

    def available(self, pid: str) -> bool:
        return self.retry_in(pid) == 0.0

    def record_success(self, pid: str, latency_s: float) -> None:
        s = self._s(pid)
        ms = latency_s * 1000
        s.ewma_latency_ms = ms if s.ewma_latency_ms is None else EWMA_ALPHA * ms + (1 - EWMA_ALPHA) * s.ewma_latency_ms
        s.successes += 1
        s.consecutive_failures = 0
        s.last_status = 200

    def record_failure(self, pid: str, err: UpstreamError) -> None:
        s = self._s(pid)
        s.failures += 1
        s.last_status = err.status
        now = self.clock()
        if err.status == 429:
            wait = err.retry_after if err.retry_after is not None else self.cooldown_s
            s.open_until = max(s.open_until, now + wait)
        elif err.status in (401, 403):
            s.open_until = max(s.open_until, now + 10 * self.cooldown_s)
        elif err.status is None or err.status >= 500:
            s.consecutive_failures += 1
            if s.consecutive_failures >= self.failure_threshold:
                s.open_until = max(s.open_until, now + self.failure_cooldown_s)
                s.consecutive_failures = 0

    def snapshot(self, pid: str) -> dict:
        s = self._s(pid)
        return {
            "available": self.available(pid),
            "retry_in_s": round(self.retry_in(pid), 1),
            "ewma_latency_ms": None if s.ewma_latency_ms is None else round(s.ewma_latency_ms),
            "successes": s.successes,
            "failures": s.failures,
            "last_status": s.last_status,
        }

"""OpenAI-shaped errors: {"error": {"message", "type", "code", "param"}}, so OpenAI SDKs raise the right class."""
from __future__ import annotations

from typing import Mapping, Optional


class APIError(Exception):
    def __init__(self, status: int, code: str, message: str, *, type_: Optional[str] = None,
                 headers: Optional[Mapping[str, str]] = None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.type = type_ or _default_type(status)
        self.headers = dict(headers or {})

    def body(self) -> dict:
        return {"error": {"message": self.message, "type": self.type, "code": self.code, "param": None}}


def _default_type(status: int) -> str:
    if status == 401:
        return "authentication_error"
    if status == 429:
        return "rate_limit_error"
    if status < 500:
        return "invalid_request_error"
    return "api_error"


class UpstreamError(Exception):
    """A provider call failed. `status` is the provider's HTTP status (None for network errors/timeouts).
    The message is for logs and admin debug output only: it may contain provider internals."""

    def __init__(self, message: str, status: Optional[int] = None, retry_after: Optional[float] = None):
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after

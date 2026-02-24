"""
Per-user rate limiting middleware for multi-tenant deployments.

Uses an in-memory token bucket per user email. Configurable via env vars:
  WORKSPACE_MCP_RATE_LIMIT_RPM     – requests per minute per user (default: 60)
  WORKSPACE_MCP_RATE_LIMIT_ENABLED – enable/disable (default: true)
"""

import logging
import os
import threading
import time
from typing import Dict

from fastmcp.server.middleware import Middleware, MiddlewareContext

logger = logging.getLogger(__name__)

_DEFAULT_RPM = 60


def _parse_bool(value: str) -> bool:
    return value.strip().lower() in ("1", "true", "yes", "on")


class _TokenBucket:
    """Simple token bucket for a single user."""

    __slots__ = ("capacity", "tokens", "refill_rate", "last_refill")

    def __init__(self, capacity: int):
        self.capacity = capacity
        self.tokens = float(capacity)
        self.refill_rate = capacity / 60.0  # tokens per second
        self.last_refill = time.monotonic()

    def consume(self) -> bool:
        now = time.monotonic()
        elapsed = now - self.last_refill
        self.tokens = min(self.capacity, self.tokens + elapsed * self.refill_rate)
        self.last_refill = now
        if self.tokens >= 1.0:
            self.tokens -= 1.0
            return True
        return False


class RateLimitMiddleware(Middleware):
    """Per-user rate limiting middleware using token buckets."""

    def __init__(self):
        super().__init__()
        self._enabled = _parse_bool(
            os.getenv("WORKSPACE_MCP_RATE_LIMIT_ENABLED", "true")
        )
        try:
            self._rpm = int(os.getenv("WORKSPACE_MCP_RATE_LIMIT_RPM", str(_DEFAULT_RPM)))
        except ValueError:
            self._rpm = _DEFAULT_RPM
        if self._rpm < 1:
            self._rpm = 1

        self._buckets: Dict[str, _TokenBucket] = {}
        self._lock = threading.Lock()

        if self._enabled:
            logger.info(
                f"Rate limiter enabled: {self._rpm} requests/minute per user"
            )
        else:
            logger.info("Rate limiter disabled via WORKSPACE_MCP_RATE_LIMIT_ENABLED")

    def _check_rate_limit(self, user_email: str) -> bool:
        """Returns True if the request is allowed, False if rate-limited."""
        with self._lock:
            bucket = self._buckets.get(user_email)
            if bucket is None:
                bucket = _TokenBucket(self._rpm)
                self._buckets[user_email] = bucket
            return bucket.consume()

    async def on_call_tool(self, context: MiddlewareContext, call_next):
        if not self._enabled:
            return await call_next(context)

        user_email = None
        if context.fastmcp_context:
            user_email = context.fastmcp_context.get_state("authenticated_user_email")

        if user_email and not self._check_rate_limit(user_email):
            from core.audit import audit_rate_limited
            audit_rate_limited(user_email, self._rpm, "1 minute")
            raise Exception(
                f"Rate limit exceeded: {self._rpm} requests per minute. "
                f"Please wait before making more requests."
            )

        return await call_next(context)

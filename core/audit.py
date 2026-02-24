"""
Structured audit logging for security events.

Provides a dedicated ``workspace_mcp.audit`` logger so security-relevant
events (auth success/failure, access denied, rate limiting) can be routed
to a separate sink independently of application debug logs.
"""

import json
import logging
from datetime import datetime, timezone
from typing import Optional

audit_logger = logging.getLogger("workspace_mcp.audit")


def _emit(event: str, user_email: Optional[str], **details):
    entry = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "event": event,
        "user_email": user_email,
    }
    if details:
        entry["details"] = details
    audit_logger.info(json.dumps(entry, default=str))


def audit_auth_success(
    user_email: str, method: str, session_id: Optional[str] = None
):
    _emit("auth_success", user_email, method=method, session_id=session_id)


def audit_auth_failure(
    reason: str,
    user_email: Optional[str] = None,
    session_id: Optional[str] = None,
):
    _emit("auth_failure", user_email, reason=reason, session_id=session_id)


def audit_access_denied(user_email: str, resource: str, reason: str):
    _emit("access_denied", user_email, resource=resource, reason=reason)


def audit_rate_limited(user_email: str, limit: int, window: str):
    _emit("rate_limited", user_email, limit=limit, window=window)

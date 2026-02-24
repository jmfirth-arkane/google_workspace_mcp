"""
Cross-tenant isolation tests.

Verifies that multi-tenant security boundaries hold: session binding,
credential access control, attachment user-scoping, and rate limiting.
"""

import sys
import os

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import pytest
from unittest.mock import MagicMock, patch


# ---------------------------------------------------------------------------
# Session binding
# ---------------------------------------------------------------------------


class TestSessionBinding:
    """Tests for immutable session-to-user binding."""

    def test_session_binding_immutable(self):
        """Storing a session for user B with the same mcp_session_id as user A raises ValueError."""
        from auth.oauth21_session_store import OAuth21SessionStore

        store = OAuth21SessionStore()

        store.store_session(
            user_email="a@test.com",
            access_token="tok_a",
            refresh_token="ref_a",
            token_uri="https://oauth2.googleapis.com/token",
            client_id="cid",
            client_secret="csecret",
            scopes=["openid"],
            expiry=None,
            session_id="sess-a",
            mcp_session_id="mcp-1",
        )

        with pytest.raises(ValueError, match="already bound"):
            store.store_session(
                user_email="b@test.com",
                access_token="tok_b",
                refresh_token="ref_b",
                token_uri="https://oauth2.googleapis.com/token",
                client_id="cid",
                client_secret="csecret",
                scopes=["openid"],
                expiry=None,
                session_id="sess-b",
                mcp_session_id="mcp-1",
            )


# ---------------------------------------------------------------------------
# Credential access control
# ---------------------------------------------------------------------------


class TestCredentialAccessControl:
    """Tests for cross-user credential denial."""

    def _make_store_with_user_a(self):
        from auth.oauth21_session_store import OAuth21SessionStore

        store = OAuth21SessionStore()
        store.store_session(
            user_email="a@test.com",
            access_token="tok_a",
            refresh_token="ref_a",
            token_uri="https://oauth2.googleapis.com/token",
            client_id="cid",
            client_secret="csecret",
            scopes=["openid"],
            expiry=None,
            session_id="sess-a",
            mcp_session_id="mcp-a",
        )
        return store

    def test_credential_access_denied_cross_user(self):
        """User B's auth token cannot retrieve user A's credentials."""
        store = self._make_store_with_user_a()

        result = store.get_credentials_with_validation(
            requested_user_email="a@test.com",
            auth_token_email="b@test.com",
        )
        assert result is None

    def test_credential_access_denied_cross_session(self):
        """A session bound to user B cannot retrieve user A's credentials."""
        store = self._make_store_with_user_a()

        # Bind a second session for user B
        store.store_session(
            user_email="b@test.com",
            access_token="tok_b",
            refresh_token="ref_b",
            token_uri="https://oauth2.googleapis.com/token",
            client_id="cid",
            client_secret="csecret",
            scopes=["openid"],
            expiry=None,
            session_id="sess-b",
            mcp_session_id="mcp-b",
        )

        result = store.get_credentials_with_validation(
            requested_user_email="a@test.com",
            session_id="mcp-b",
        )
        assert result is None


# ---------------------------------------------------------------------------
# Attachment user-scoping
# ---------------------------------------------------------------------------


class TestAttachmentUserScoping:
    """Tests for attachment metadata user partitioning."""

    def _make_storage(self):
        from core.attachment_storage import AttachmentStorage

        return AttachmentStorage()

    def _save_test_attachment(self, storage, user_email=None):
        import base64

        data = base64.urlsafe_b64encode(b"test data").decode()
        return storage.save_attachment(
            base64_data=data,
            filename="test.txt",
            mime_type="text/plain",
            user_email=user_email,
        )

    def test_attachment_metadata_user_scoped(self):
        """User B cannot access user A's attachment."""
        storage = self._make_storage()
        result = self._save_test_attachment(storage, user_email="a@test.com")

        # User B should not see it
        assert storage.get_attachment_metadata(result.file_id, user_email="b@test.com") is None
        assert storage.get_attachment_path(result.file_id, user_email="b@test.com") is None

        # User A should see it
        assert storage.get_attachment_metadata(result.file_id, user_email="a@test.com") is not None
        assert storage.get_attachment_path(result.file_id, user_email="a@test.com") is not None

    def test_attachment_metadata_no_user_backwards_compatible(self):
        """Attachments saved without user_email are accessible without user_email."""
        storage = self._make_storage()
        result = self._save_test_attachment(storage, user_email=None)

        # No user_email on either side should still work
        assert storage.get_attachment_metadata(result.file_id) is not None
        assert storage.get_attachment_path(result.file_id) is not None

    @pytest.mark.asyncio
    async def test_attachment_endpoint_requires_auth(self):
        """The /attachments/{file_id} endpoint returns 401 without Authorization header."""
        from core.server import serve_attachment

        # Create a mock request with no Authorization header
        mock_request = MagicMock()
        mock_request.path_params = {"file_id": "nonexistent-id"}
        mock_request.headers = {}

        with patch("core.server.is_oauth21_enabled", return_value=True), \
             patch("core.server._auth_provider", new=MagicMock()):
            response = await serve_attachment(mock_request)
            assert response.status_code == 401


# ---------------------------------------------------------------------------
# Rate limiter
# ---------------------------------------------------------------------------


class TestRateLimiter:
    """Tests for per-user rate limiting."""

    def _make_limiter(self, rpm=5):
        from core.rate_limiter import _TokenBucket

        return _TokenBucket(capacity=rpm)

    def test_rate_limiter_per_user(self):
        """Rate limits are tracked independently per user."""
        from core.rate_limiter import RateLimitMiddleware

        with patch.dict(os.environ, {"WORKSPACE_MCP_RATE_LIMIT_RPM": "2"}):
            limiter = RateLimitMiddleware()

        # Exhaust user A's limit
        assert limiter._check_rate_limit("a@test.com") is True
        assert limiter._check_rate_limit("a@test.com") is True
        assert limiter._check_rate_limit("a@test.com") is False

        # User B should still have capacity
        assert limiter._check_rate_limit("b@test.com") is True

    def test_rate_limiter_blocks_excess(self):
        """Rate limiter blocks requests after exceeding configured RPM."""
        from core.rate_limiter import RateLimitMiddleware

        with patch.dict(os.environ, {"WORKSPACE_MCP_RATE_LIMIT_RPM": "3"}):
            limiter = RateLimitMiddleware()

        for _ in range(3):
            assert limiter._check_rate_limit("user@test.com") is True

        # 4th request should be blocked
        assert limiter._check_rate_limit("user@test.com") is False

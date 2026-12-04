from typing import TYPE_CHECKING
from unittest.mock import MagicMock, patch

import pytest
from django.test import RequestFactory, override_settings
from django.urls import reverse
from django.urls.exceptions import Resolver404

if TYPE_CHECKING:
    from baseapp_auth.allauth.account.adapter import AccountAdapter


@pytest.fixture
def adapter() -> "AccountAdapter":
    """Create an instance of AccountAdapter for testing."""
    from baseapp_auth.allauth.account.adapter import AccountAdapter

    return AccountAdapter()


@pytest.fixture
def request_factory() -> RequestFactory:
    """Create a RequestFactory for generating test requests."""
    return RequestFactory()


class TestAccountAdapterIsOpenForSignup:
    """Tests for the is_open_for_signup method."""

    def test_signup_disabled_by_default(self, adapter, request_factory) -> None:
        """Test that signup is disabled when ALLAUTH_ADMIN_SIGNUP_ENABLED is not set."""
        request = request_factory.get("/")
        assert adapter.is_open_for_signup(request) is False

    @override_settings(ALLAUTH_ADMIN_SIGNUP_ENABLED=True)
    def test_signup_enabled_when_setting_is_true(self, adapter, request_factory) -> None:
        """Test that signup is enabled when ALLAUTH_ADMIN_SIGNUP_ENABLED is True."""
        request = request_factory.get("/")
        assert adapter.is_open_for_signup(request) is True

    @override_settings(ALLAUTH_ADMIN_SIGNUP_ENABLED=False)
    def test_signup_disabled_when_setting_is_false(self, adapter, request_factory) -> None:
        """Test that signup is disabled when ALLAUTH_ADMIN_SIGNUP_ENABLED is False."""
        request = request_factory.get("/")
        assert adapter.is_open_for_signup(request) is False


class TestAccountAdapterGetLoginRedirectUrl:
    """Tests for the get_login_redirect_url method security validation."""

    def test_redirects_to_default_when_no_next_parameter(self, adapter, request_factory) -> None:
        """Test that default redirect URL is used when no 'next' parameter is provided."""
        request = request_factory.get("/")
        request.get_host = MagicMock(return_value="example.com")
        request.is_secure = MagicMock(return_value=False)

        url = adapter.get_login_redirect_url(request)
        assert url == reverse("admin:index")

    @override_settings(ACCOUNT_LOGIN_REDIRECT_URL="admin:index")
    def test_uses_account_login_redirect_url_setting(self, adapter, request_factory) -> None:
        """Test that ACCOUNT_LOGIN_REDIRECT_URL setting is used when configured."""
        request = request_factory.get("/")
        request.get_host = MagicMock(return_value="example.com")
        request.is_secure = MagicMock(return_value=False)

        url = adapter.get_login_redirect_url(request)
        assert url == reverse("admin:index")

    @override_settings(ACCOUNT_LOGIN_REDIRECT_URL="/custom-redirect/")
    def test_uses_full_url_from_setting(self, adapter, request_factory) -> None:
        """Test that full URLs from ACCOUNT_LOGIN_REDIRECT_URL are returned directly."""
        request = request_factory.get("/")
        request.get_host = MagicMock(return_value="example.com")
        request.is_secure = MagicMock(return_value=False)

        url = adapter.get_login_redirect_url(request)
        assert url == "/custom-redirect/"

    def test_accepts_valid_admin_url_via_next_parameter(self, adapter, request_factory) -> None:
        """Test that valid admin URLs via 'next' parameter are accepted."""
        request = request_factory.get("/", {"next": "/admin/"})
        request.get_host = MagicMock(return_value="example.com")
        request.is_secure = MagicMock(return_value=False)

        url = adapter.get_login_redirect_url(request)
        assert url == "/admin/"

    def test_accepts_valid_admin_url_via_post(self, adapter, request_factory) -> None:
        """Test that valid admin URLs via POST 'next' parameter are accepted."""
        request = request_factory.post("/", {"next": "/admin/users/user/"})
        request.get_host = MagicMock(return_value="example.com")
        request.is_secure = MagicMock(return_value=False)

        url = adapter.get_login_redirect_url(request)
        # Path is normalized (trailing slash removed by normpath)
        assert url == "/admin/users/user"

    def test_rejects_non_admin_url(self, adapter, request_factory) -> None:
        """Test that non-admin URLs are rejected even if they pass host validation."""
        request = request_factory.get("/", {"next": "/accounts/profile/"})
        request.get_host = MagicMock(return_value="example.com")
        request.is_secure = MagicMock(return_value=False)

        url = adapter.get_login_redirect_url(request)
        # Should fall back to default redirect
        assert url == reverse("admin:index")

    def test_rejects_path_traversal_attempt(self, adapter, request_factory) -> None:
        """Test that path traversal attacks are prevented."""
        request = request_factory.get("/", {"next": "/admin/../sensitive-page"})
        request.get_host = MagicMock(return_value="example.com")
        request.is_secure = MagicMock(return_value=False)

        url = adapter.get_login_redirect_url(request)
        # Path traversal should be normalized and fail namespace check
        assert url == reverse("admin:index")

    def test_rejects_path_traversal_with_multiple_dots(self, adapter, request_factory) -> None:
        """Test that multiple path traversal attempts are prevented."""
        request = request_factory.get("/", {"next": "/admin/../../etc/passwd"})
        request.get_host = MagicMock(return_value="example.com")
        request.is_secure = MagicMock(return_value=False)

        url = adapter.get_login_redirect_url(request)
        assert url == reverse("admin:index")

    def test_rejects_url_with_different_host(self, adapter, request_factory) -> None:
        """Test that URLs with different hosts are rejected."""
        request = request_factory.get("/", {"next": "http://evil.com/admin/"})  # NOSONAR
        request.get_host = MagicMock(return_value="example.com")
        request.is_secure = MagicMock(return_value=False)

        url = adapter.get_login_redirect_url(request)
        assert url == reverse("admin:index")

    def test_rejects_invalid_url_that_does_not_resolve(self, adapter, request_factory) -> None:
        """Test that URLs that don't resolve to a view are rejected."""
        request = request_factory.get("/", {"next": "/admin/nonexistent-view-12345/"})
        request.get_host = MagicMock(return_value="example.com")
        request.is_secure = MagicMock(return_value=False)

        with patch("baseapp_auth.allauth.account.adapter.resolve") as mock_resolve:
            mock_resolve.side_effect = Resolver404("URL not found")
            url = adapter.get_login_redirect_url(request)
            assert url == reverse("admin:index")

    def test_rejects_url_with_wrong_namespace(self, adapter, request_factory) -> None:
        """Test that URLs resolving to non-admin namespaces are rejected."""
        request = request_factory.get("/", {"next": "/admin/accounts/login/"})
        request.get_host = MagicMock(return_value="example.com")
        request.is_secure = MagicMock(return_value=False)

        with patch("baseapp_auth.allauth.account.adapter.resolve") as mock_resolve:
            mock_resolved = MagicMock()
            mock_resolved.namespace = "accounts"  # Wrong namespace
            mock_resolve.return_value = mock_resolved
            url = adapter.get_login_redirect_url(request)
            assert url == reverse("admin:index")

    def test_accepts_url_with_admin_namespace(self, adapter, request_factory) -> None:
        """Test that URLs with admin namespace are accepted."""
        request = request_factory.get("/", {"next": "/admin/users/user/"})
        request.get_host = MagicMock(return_value="example.com")
        request.is_secure = MagicMock(return_value=False)

        with patch("baseapp_auth.allauth.account.adapter.resolve") as mock_resolve:
            mock_resolved = MagicMock()
            mock_resolved.namespace = "admin"
            mock_resolve.return_value = mock_resolved
            url = adapter.get_login_redirect_url(request)
            # Path is normalized (trailing slash removed by normpath)
            assert url == "/admin/users/user"

    def test_requires_https_when_request_is_secure(self, adapter, request_factory) -> None:
        """Test that HTTPS is required when request is secure."""
        request = request_factory.get("/", {"next": "http://example.com/admin/"})  # NOSONAR
        request.get_host = MagicMock(return_value="example.com")
        request.is_secure = MagicMock(return_value=True)

        url = adapter.get_login_redirect_url(request)
        # HTTP URL should be rejected when request is secure
        assert url == reverse("admin:index")

    @override_settings(ACCOUNT_LOGIN_REDIRECT_URL="https://external-site.com/dashboard")
    def test_accepts_external_https_url_from_setting(self, adapter, request_factory) -> None:
        """Test that external HTTPS URLs from settings are accepted."""
        request = request_factory.get("/")
        request.get_host = MagicMock(return_value="example.com")
        request.is_secure = MagicMock(return_value=False)

        url = adapter.get_login_redirect_url(request)
        assert url == "https://external-site.com/dashboard"


class TestAccountAdapterGetPasswordChangeRedirectUrl:
    """Tests for the get_password_change_redirect_url method."""

    def test_redirects_to_default_when_no_setting(self, adapter, request_factory, settings) -> None:
        """Test that the default, account_change_password_done, falls back to admin:index.

        No URL is registered under that name (allauth has no "done" view), so it never resolves.
        """
        del settings.ACCOUNT_PASSWORD_CHANGE_REDIRECT_URL
        request = request_factory.get("/")
        url = adapter.get_password_change_redirect_url(request)
        assert url == reverse("admin:index")

    @override_settings(ACCOUNT_PASSWORD_CHANGE_REDIRECT_URL="account_change_password")  # NOSONAR
    def test_uses_account_password_change_redirect_url_setting(
        self, adapter, request_factory
    ) -> None:
        """Test that ACCOUNT_PASSWORD_CHANGE_REDIRECT_URL setting is used."""
        request = request_factory.get("/")
        url = adapter.get_password_change_redirect_url(request)
        assert url == reverse("account_change_password")

    @override_settings(ACCOUNT_PASSWORD_CHANGE_REDIRECT_URL="nonexistent_url_name")  # NOSONAR
    def test_falls_back_to_admin_index_when_url_name_does_not_resolve(
        self, adapter, request_factory
    ) -> None:
        """Test that an unresolvable URL name falls back to admin:index."""
        request = request_factory.get("/")
        url = adapter.get_password_change_redirect_url(request)
        assert url == reverse("admin:index")

    @override_settings(ACCOUNT_PASSWORD_CHANGE_REDIRECT_URL="/custom-password-done/")  # NOSONAR
    def test_uses_full_url_from_setting(self, adapter, request_factory) -> None:
        """Test that full URLs from ACCOUNT_PASSWORD_CHANGE_REDIRECT_URL are returned directly."""
        request = request_factory.get("/")
        url = adapter.get_password_change_redirect_url(request)
        assert url == "/custom-password-done/"

    @override_settings(ACCOUNT_PASSWORD_CHANGE_REDIRECT_URL="https://external.com/done")  # NOSONAR
    def test_uses_external_url_from_setting(self, adapter, request_factory) -> None:
        """Test that external URLs from ACCOUNT_PASSWORD_CHANGE_REDIRECT_URL are returned directly."""
        request = request_factory.get("/")
        url = adapter.get_password_change_redirect_url(request)
        assert url == "https://external.com/done"

    @override_settings(ACCOUNT_PASSWORD_CHANGE_REDIRECT_URL="admin:index")  # NOSONAR
    def test_uses_url_name_from_setting(self, adapter, request_factory) -> None:
        """Test that URL names from ACCOUNT_PASSWORD_CHANGE_REDIRECT_URL are reversed."""
        request = request_factory.get("/")
        url = adapter.get_password_change_redirect_url(request)
        assert url == reverse("admin:index")


class TestAccountAdapterGetClientIp:
    """The client IP allauth's rate limits are keyed on (see "Client IP behind a proxy")."""

    def test_forwarded_for_is_ignored_by_default(self, adapter, request_factory) -> None:
        request = request_factory.get(
            "/", HTTP_X_FORWARDED_FOR="203.0.113.7", REMOTE_ADDR="10.0.0.2"
        )
        assert adapter.get_client_ip(request) == "10.0.0.2"

    @override_settings(ALLAUTH_TRUSTED_PROXY_COUNT=1)
    def test_trusted_proxy_count_reads_the_client_from_forwarded_for(
        self, adapter, request_factory
    ) -> None:
        request = request_factory.get(
            "/", HTTP_X_FORWARDED_FOR="198.51.100.9, 203.0.113.7", REMOTE_ADDR="10.0.0.2"
        )
        assert adapter.get_client_ip(request) == "203.0.113.7"

    @override_settings(ALLAUTH_TRUSTED_CLIENT_IP_HEADER="X-Real-IP")
    def test_trusted_client_ip_header_wins(self, adapter, request_factory) -> None:
        request = request_factory.get(
            "/",
            HTTP_X_REAL_IP="203.0.113.7",
            HTTP_X_FORWARDED_FOR="198.51.100.9",
            REMOTE_ADDR="10.0.0.2",
        )
        assert adapter.get_client_ip(request) == "203.0.113.7"

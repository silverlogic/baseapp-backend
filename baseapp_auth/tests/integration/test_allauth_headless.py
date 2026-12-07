from collections.abc import Generator
from typing import Any
from unittest.mock import patch

import pytest
from allauth.socialaccount.models import SocialApp
from allauth.socialaccount.providers.google.views import OAuth2Error
from django.contrib.auth import get_user_model
from django.contrib.sites.models import Site
from django.test import override_settings
from rest_framework.test import APIClient

import baseapp_auth.tests.helpers as h
from baseapp_auth.tests.mixins import ApiMixin

User = get_user_model()
UserFactory = h.get_user_factory()

pytestmark = pytest.mark.django_db


class TestAllauthHeadlessSignup(ApiMixin):
    view_name = "headless:app:account:signup"

    @pytest.fixture
    def signup_data(self) -> dict[str, str]:
        return {
            "email": "newuser@example.com",
            "password": "Securepassword123.",  # NOSONAR
            "first_name": "Test",
            "last_name": "User",
        }

    def test_signup_creates_user_and_returns_tokens(self, client, signup_data) -> None:
        r = client.post(self.reverse(), signup_data)
        assert r.status_code == 200

        assert User.objects.filter(email=signup_data["email"]).exists()
        user = User.objects.get(email=signup_data["email"])
        assert user.check_password(signup_data["password"])  # NOSONAR

        response_data = r.json()
        meta = response_data.get("meta")
        assert meta is not None
        assert "access_token" in meta
        assert "refresh_token" in meta
        assert meta.get("is_authenticated")

    def test_signup_with_duplicate_email_returns_error(self, client, signup_data) -> None:
        UserFactory(email=signup_data["email"])
        r = client.post(self.reverse(), signup_data)
        assert r.status_code == 400

        response_data = r.json()
        assert "errors" in response_data

    def test_signup_with_weak_password_returns_error(self, client, signup_data) -> None:
        signup_data["password"] = "123"  # NOSONAR
        r = client.post(self.reverse(), signup_data)
        assert r.status_code == 400

        response_data = r.json()
        assert "errors" in response_data

    def test_signup_email_is_normalized_to_lowercase(self, client, signup_data) -> None:
        signup_data["email"] = "NewUser@EXAMPLE.COM"
        r = client.post(self.reverse(), signup_data)
        assert r.status_code == 200

        assert User.objects.filter(email="newuser@example.com").exists()

    def test_signup_with_missing_email_returns_error(self, client, signup_data) -> None:
        del signup_data["email"]
        r = client.post(self.reverse(), signup_data)
        assert r.status_code == 400

        response_data = r.json()
        assert "errors" in response_data

    def test_signup_with_missing_password_returns_error(self, client, signup_data) -> None:
        del signup_data["password"]
        r = client.post(self.reverse(), signup_data)
        assert r.status_code == 400

        response_data = r.json()
        assert "errors" in response_data


class TestAllauthHeadlessLogin(ApiMixin):
    view_name = "headless:app:account:login"

    @pytest.fixture
    def login_data(self) -> dict[str, str]:
        return {
            "email": "testuser@example.com",
            "password": "testpassword123",  # NOSONAR
        }

    @pytest.fixture
    def existing_user(self, login_data) -> "User":
        return UserFactory(email=login_data["email"], password=login_data["password"])  # NOSONAR

    def test_login_with_valid_credentials_returns_tokens(
        self, client, login_data, existing_user
    ) -> None:
        r = client.post(self.reverse(), login_data)
        assert r.status_code == 200

        response_data = r.json()

        meta = response_data.get("meta")
        assert meta is not None
        assert "access_token" in meta
        assert "refresh_token" in meta
        assert meta.get("is_authenticated")

        data = response_data.get("data")
        assert data is not None
        assert "user" in data
        assert data["user"]["email"] == login_data["email"]

    def test_login_with_invalid_email_returns_error(self, client, login_data) -> None:
        login_data["email"] = "nonexistent@example.com"
        r = client.post(self.reverse(), login_data)
        assert r.status_code == 400

        response_data = r.json()
        assert "errors" in response_data

    def test_login_with_invalid_password_returns_error(
        self, client, login_data, existing_user
    ) -> None:
        login_data["password"] = "wrongpassword"  # NOSONAR
        r = client.post(self.reverse(), login_data)
        assert r.status_code == 400

        response_data = r.json()
        assert "errors" in response_data

    def test_login_with_missing_email_returns_error(self, client, login_data) -> None:
        del login_data["email"]
        r = client.post(self.reverse(), login_data)
        assert r.status_code == 400

        response_data = r.json()
        assert "errors" in response_data

    def test_login_with_missing_password_returns_error(self, client, login_data) -> None:
        del login_data["password"]
        r = client.post(self.reverse(), login_data)
        assert r.status_code == 400

        response_data = r.json()
        assert "errors" in response_data


class TestAllauthHeadlessLogout(ApiMixin):
    view_name = "headless:app:account:current_session"
    protected_endpoint = "/v1/users/me"

    @pytest.fixture
    def authenticated_client_with_tokens(
        self, client
    ) -> Generator[tuple[APIClient, str, str, "User"], None, None]:
        user = UserFactory(email="testuser@example.com", password="testpass123")  # NOSONAR

        login_response = client.post(
            self.reverse(view_name="headless:app:account:login"),
            {"email": user.email, "password": "testpass123"},  # NOSONAR
        )

        response_data = login_response.json()
        access_token = response_data.get("meta").get("access_token")
        refresh_token = response_data.get("meta").get("refresh_token")

        client.credentials(HTTP_AUTHORIZATION=f"Bearer {access_token}")

        yield client, access_token, refresh_token, user

        client.credentials()

    def test_logout_invalidates_access_token(self, authenticated_client_with_tokens) -> None:
        client, _, _, _ = authenticated_client_with_tokens

        r = client.delete(self.reverse())
        assert r.status_code == 401

        r = client.get(self.protected_endpoint)
        assert r.status_code == 401

    def test_logout_without_authentication_returns_error(self, client) -> None:
        r = client.delete(self.reverse())
        assert r.status_code == 401


class TestAllauthHeadlessTokenRefresh(ApiMixin):
    view_name = "headless:app:tokens:refresh"

    @pytest.fixture
    def refresh_token(self, client) -> str:
        user = UserFactory(email="testuser@example.com", password="testpass123")  # NOSONAR

        login_response = client.post(
            self.reverse(view_name="headless:app:account:login"),
            {"email": user.email, "password": "testpass123"},  # NOSONAR
        )

        response_data = login_response.json()
        return response_data.get("meta").get("refresh_token")

    def test_refresh_with_valid_token_returns_new_tokens(self, client, refresh_token) -> None:
        r = client.post(self.reverse(), {"refresh_token": refresh_token})
        assert r.status_code == 200

        response_data = r.json()
        data = response_data.get("data")
        assert data is not None
        assert "access_token" in data

        # The refresh token rotation is configurable
        # so we may not always have a new refresh token in the response.
        if "refresh_token" in data:
            assert data["refresh_token"] != refresh_token

    def test_refresh_after_password_change_outside_allauth_returns_error(
        self, client, refresh_token
    ) -> None:
        # The session still exists, but its auth hash no longer matches the user's password, as
        # after `/users/change-password` or an admin password change.
        user = User.objects.get(email="testuser@example.com")
        user.set_password("Newpassword456.")  # NOSONAR
        user.save()

        r = client.post(self.reverse(), {"refresh_token": refresh_token})

        assert r.status_code == 400
        assert r.json().get("status") == 400

    def test_refresh_for_deactivated_user_returns_error(self, client, refresh_token) -> None:
        User.objects.filter(email="testuser@example.com").update(is_active=False)

        r = client.post(self.reverse(), {"refresh_token": refresh_token})

        assert r.status_code == 400
        assert r.json().get("status") == 400

    def test_refresh_for_deleted_user_returns_error(self, client, refresh_token) -> None:
        User.objects.filter(email="testuser@example.com").delete()

        r = client.post(self.reverse(), {"refresh_token": refresh_token})

        assert r.status_code == 400
        assert r.json().get("status") == 400

    def test_refresh_on_another_device_after_allauth_password_change_returns_error(
        self, client, refresh_token
    ) -> None:
        other_device = APIClient()
        login_response = other_device.post(
            self.reverse(view_name="headless:app:account:login"),
            {"email": "testuser@example.com", "password": "testpass123"},  # NOSONAR
        )
        access_token = login_response.json()["meta"]["access_token"]
        change_response = other_device.post(
            self.reverse(view_name="headless:app:account:change_password"),
            {"current_password": "testpass123", "new_password": "Newpassword456."},  # NOSONAR
            HTTP_AUTHORIZATION=f"Bearer {access_token}",
        )
        assert change_response.status_code == 200

        r = client.post(self.reverse(), {"refresh_token": refresh_token})

        assert r.status_code == 400
        assert r.json().get("status") == 400

    def test_refresh_with_invalid_token_returns_error(self, client) -> None:
        r = client.post(self.reverse(), {"refresh_token": "invalid_token"})
        assert r.status_code == 400

        response_data = r.json()
        assert response_data.get("status") == 400

    def test_refresh_with_missing_token_returns_error(self, client) -> None:
        r = client.post(self.reverse(), {})
        assert r.status_code == 400

        response_data = r.json()
        assert response_data.get("status") == 400


class TestAllauthHeadlessAccessTokenAfterPasswordChange(ApiMixin):
    view_name = "headless:app:account:change_password"
    protected_endpoint = "/v1/users/me"

    @pytest.fixture
    def access_token(self, client) -> str:
        user = UserFactory(email="testuser@example.com", password="testpass123")  # NOSONAR

        login_response = client.post(
            self.reverse(view_name="headless:app:account:login"),
            {"email": user.email, "password": "testpass123"},  # NOSONAR
        )

        return login_response.json()["meta"]["access_token"]

    def test_access_token_is_rejected_after_password_change_outside_allauth(
        self, client, access_token
    ) -> None:
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {access_token}")
        assert client.get(self.protected_endpoint).status_code == 200

        user = User.objects.get(email="testuser@example.com")
        user.set_password("Newpassword456.")  # NOSONAR
        user.save()

        assert client.get(self.protected_endpoint).status_code == 401

    def test_access_token_on_another_device_is_rejected_after_allauth_password_change(
        self, client, access_token
    ) -> None:
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {access_token}")
        assert client.get(self.protected_endpoint).status_code == 200

        other_device = APIClient()
        login_response = other_device.post(
            self.reverse(view_name="headless:app:account:login"),
            {"email": "testuser@example.com", "password": "testpass123"},  # NOSONAR
        )
        other_access_token = login_response.json()["meta"]["access_token"]
        change_response = other_device.post(
            self.reverse(),
            {"current_password": "testpass123", "new_password": "Newpassword456."},  # NOSONAR
            HTTP_AUTHORIZATION=f"Bearer {other_access_token}",
        )
        assert change_response.status_code == 200

        assert client.get(self.protected_endpoint).status_code == 401


class TestAllauthHeadlessPasswordReset(ApiMixin):
    view_name = "headless:app:account:request_password_reset"

    @pytest.fixture
    def existing_user(self) -> "User":
        return UserFactory(email="testuser@example.com", password="oldpassword123")  # NOSONAR

    def test_password_reset_request_returns_success(self, client, existing_user) -> None:
        r = client.post(self.reverse(), {"email": existing_user.email})
        assert r.status_code in [200, 302]

    def test_password_reset_request_with_nonexistent_email_returns_success(self, client) -> None:
        r = client.post(self.reverse(), {"email": "nonexistent@example.com"})
        assert r.status_code in [200, 302]

    def test_password_reset_request_with_missing_email_returns_error(self, client) -> None:
        r = client.post(self.reverse(), {})
        assert r.status_code == 400

        response_data = r.json()
        assert "errors" in response_data


class TestAllauthHeadlessProtectedEndpoints(ApiMixin):
    view_name = "headless:app:account:current_session"
    protected_endpoint = "/v1/users/me"

    @pytest.fixture
    def authenticated_client(self, client) -> Generator[tuple[APIClient, "User"], None, None]:
        user = UserFactory(email="testuser@example.com", password="testpass123")  # NOSONAR

        login_response = client.post(
            self.reverse(view_name="headless:app:account:login"),
            {"email": user.email, "password": "testpass123"},  # NOSONAR
        )

        response_data = login_response.json()
        access_token = response_data.get("meta").get("access_token")
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {access_token}")

        yield client, user

        client.credentials()

    def test_protected_endpoint_with_valid_token_returns_user_data(
        self, authenticated_client
    ) -> None:
        client, user = authenticated_client
        r = client.get(self.protected_endpoint)
        assert r.status_code == 200

        response_data = r.json()
        assert "email" in response_data
        assert response_data["email"] == user.email

    def test_protected_endpoint_rejects_invalid_token(self, client) -> None:
        client.credentials(HTTP_AUTHORIZATION="Bearer invalid_token")
        r = client.get(self.protected_endpoint)
        assert r.status_code == 401

    def test_protected_endpoint_rejects_missing_token(self, client) -> None:
        r = client.get(self.protected_endpoint)
        assert r.status_code == 401

    def test_protected_endpoint_rejects_malformed_authorization_header(self, client) -> None:
        client.credentials(HTTP_AUTHORIZATION="InvalidFormat token123")
        r = client.get(self.protected_endpoint)
        assert r.status_code == 401

    def test_protected_endpoint_rejects_expired_token(self, client) -> None:
        client.credentials(
            HTTP_AUTHORIZATION="Bearer eyJ0eXAiOiJKV1QiLCJhbGciOiJIUzI1NiJ9.eyJ0b2tlbl90eXBlIjoiYWNjZXNzIiwiZXhwIjoxNjAwMDAwMDAwLCJqdGkiOiJ0ZXN0In0.invalid"
        )
        r = client.get(self.protected_endpoint)
        assert r.status_code == 401


class TestAllauthHeadlessGoogleOAuth(ApiMixin):
    view_name = "headless:app:socialaccount:provider_token"

    @pytest.fixture
    def google_client_id(self) -> str:
        return "google-client-id"

    @pytest.fixture
    def google_social_app(self, google_client_id) -> SocialApp:
        social_app = SocialApp.objects.create(
            provider="google",
            name="Google",
            client_id=google_client_id,
            secret="google-secret",  # NOSONAR
        )
        site, _ = Site.objects.get_or_create(
            id=1, defaults={"domain": "testserver", "name": "testserver"}
        )
        social_app.sites.add(site)
        return social_app

    @pytest.fixture
    def provider_payload(self, google_client_id) -> dict[str, Any]:
        return {
            "provider": "google",
            "process": "login",
            "token": {
                "client_id": google_client_id,
                "id_token": "valid-google-id-token",
            },
        }

    @staticmethod
    def _google_identity(email: str) -> dict[str, Any]:
        return {
            "sub": "google-user-id-123",
            "email": email,
            "email_verified": True,
            "given_name": "Google",
            "family_name": "User",
            "name": "Google User",
        }

    @patch("allauth.socialaccount.providers.google.views._verify_and_decode")
    def test_google_login_creates_user_and_returns_tokens(
        self,
        mock_verify_and_decode,
        client,
        google_social_app,
        provider_payload,
    ) -> None:
        mock_verify_and_decode.return_value = self._google_identity("google.new@example.com")

        r = client.post(self.reverse(), provider_payload)
        assert r.status_code == 200

        response_data = r.json()
        meta = response_data.get("meta")
        assert meta is not None
        assert "access_token" in meta
        assert "refresh_token" in meta
        assert meta.get("is_authenticated")

        data = response_data.get("data")
        assert data is not None
        assert data.get("user", {}).get("email") == "google.new@example.com"
        assert User.objects.filter(email="google.new@example.com").exists()

    @patch("allauth.socialaccount.providers.google.views._verify_and_decode")
    def test_google_login_existing_user_without_linked_social_returns_401_no_duplicate(
        self,
        mock_verify_and_decode,
        client,
        google_social_app,
        provider_payload,
    ) -> None:
        """With SOCIALACCOUNT_EMAIL_AUTHENTICATION disabled, existing local user gets 401."""
        existing_user = UserFactory(email="google.existing@example.com")
        mock_verify_and_decode.return_value = self._google_identity(existing_user.email)

        r = client.post(self.reverse(), provider_payload)
        assert r.status_code == 401

        # No duplicate user created; still exactly one user with this email
        assert User.objects.filter(email=existing_user.email).count() == 1

    @override_settings(
        SOCIALACCOUNT_PROVIDERS={
            "google": {
                "SCOPE": ["profile", "email"],
                "AUTH_PARAMS": {"access_type": "online"},
                "OAUTH_PKCE_ENABLED": False,
                "VERIFIED_EMAIL": True,
                "EMAIL_AUTHENTICATION": True,
            }
        }
    )
    @patch("allauth.socialaccount.providers.google.views._verify_and_decode")
    def test_google_login_existing_user_returns_tokens_without_duplicate_user(
        self,
        mock_verify_and_decode,
        client,
        google_social_app,
        provider_payload,
    ) -> None:
        """With EMAIL_AUTHENTICATION enabled, existing local user gets tokens and no duplicate."""
        existing_user = UserFactory(email="google.existing@example.com")
        mock_verify_and_decode.return_value = self._google_identity(existing_user.email)

        r = client.post(self.reverse(), provider_payload)
        assert r.status_code == 200

        response_data = r.json()
        meta = response_data.get("meta")
        assert meta is not None
        assert "access_token" in meta
        assert "refresh_token" in meta
        assert meta.get("is_authenticated")

        assert User.objects.filter(email=existing_user.email).count() == 1

    @patch("allauth.socialaccount.providers.google.views._verify_and_decode")
    def test_google_login_with_invalid_token_returns_error(
        self,
        mock_verify_and_decode,
        client,
        google_social_app,
        provider_payload,
    ) -> None:
        mock_verify_and_decode.side_effect = OAuth2Error("invalid token")

        r = client.post(self.reverse(), provider_payload)
        assert r.status_code == 400

        response_data = r.json()
        assert response_data.get("status") == 400
        assert "errors" in response_data
        assert any(error.get("param") == "token" for error in response_data["errors"])

    def test_google_login_with_client_id_mismatch_returns_error(
        self,
        client,
        google_social_app,
        provider_payload,
    ) -> None:
        provider_payload["token"]["client_id"] = "different-client-id"

        r = client.post(self.reverse(), provider_payload)
        assert r.status_code == 400

        response_data = r.json()
        assert response_data.get("status") == 400
        assert "errors" in response_data
        assert any(error.get("param") == "token" for error in response_data["errors"])

    def test_google_login_with_missing_provider_returns_error(
        self, client, provider_payload
    ) -> None:
        del provider_payload["provider"]

        r = client.post(self.reverse(), provider_payload)
        assert r.status_code == 400

        response_data = r.json()
        assert response_data.get("status") == 400
        assert "errors" in response_data
        assert any(error.get("param") == "provider" for error in response_data["errors"])

    def test_google_login_with_invalid_token_payload_shape_returns_error(
        self,
        client,
        google_social_app,
        provider_payload,
    ) -> None:
        provider_payload["token"] = "invalid-token-shape"

        r = client.post(self.reverse(), provider_payload)
        assert r.status_code == 400

        response_data = r.json()
        assert response_data.get("status") == 400
        assert "errors" in response_data
        assert any(error.get("param") == "token" for error in response_data["errors"])

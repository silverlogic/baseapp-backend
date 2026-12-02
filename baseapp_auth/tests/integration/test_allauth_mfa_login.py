from unittest.mock import patch

import jwt
import pyotp
import pytest
from allauth.socialaccount.models import SocialAccount, SocialApp
from django.conf import settings
from django.contrib.sites.models import Site
from django.core.cache import cache
from freezegun import freeze_time

import baseapp_auth.tests.helpers as h
from baseapp_core.tests.fixtures import Client

from .conftest import AUTHENTICATE, LOGIN, MFA_USER_PASSWORD, RECOVERY, TOTP, _url  # noqa: F401

pytestmark = pytest.mark.django_db


def _flows(r):
    return r.json()["data"]["flows"]


def _assert_pending(r):
    assert r.status_code == 401, r.content
    mfa = [f for f in _flows(r) if f["id"] == "mfa_authenticate"]
    assert len(mfa) == 1 and mfa[0]["is_pending"] is True
    assert set(mfa[0]["types"]) == {"totp", "recovery_codes"}


def test_password_login_returns_pending_mfa(totp_user):
    r = totp_user.login()
    _assert_pending(r)
    meta = r.json()["meta"]
    assert meta["is_authenticated"] is False
    if totp_user.client_kind == "app":
        assert meta["session_token"]
        assert "access_token" not in meta
    else:
        assert "access_token" not in meta


def test_2fa_authenticate_with_totp_issues_jwt(totp_user):
    _assert_pending(totp_user.login())
    r = totp_user.authenticate(totp_user.totp().now())
    assert r.status_code == 200, r.content
    body = r.json()
    assert body["meta"]["is_authenticated"] is True
    assert body["data"]["user"]["email"] == totp_user.user.email
    if totp_user.client_kind == "app":
        meta = body["meta"]
        assert meta["access_token"] and meta["refresh_token"]
        payload = jwt.decode(
            meta["access_token"],
            settings.HEADLESS_JWT_PUBLIC_KEY,
            algorithms=["RS256"],
            options={"verify_aud": False},
        )
        # The JWT itself is minimal (sub/sid/jti/...); the custom user payload from
        # AllAuthUserProfileJWTTokenStrategy is returned alongside it in `meta`.
        assert payload["sub"] == str(totp_user.user.pk)
        assert payload["token_use"] == "access"
        assert meta["email"] == totp_user.user.email
        assert meta["profile"]["id"]
        # The token works.
        r2 = totp_user.client.get(
            _url("app", "auth/session"),
            HTTP_AUTHORIZATION=f"Bearer {meta['access_token']}",
        )
        assert r2.status_code == 200
    else:
        assert "access_token" not in body["meta"]
        r2 = totp_user.client.get(_url("browser", "auth/session"))
        assert r2.status_code == 200


def test_2fa_wrong_code(totp_user):
    _assert_pending(totp_user.login())
    r = totp_user.authenticate("000000")
    assert r.status_code == 400, r.content
    assert r.json()["errors"][0]["param"] == "code"
    # Flow is still pending: the same session can still finish with a valid code.
    r = totp_user.authenticate(totp_user.totp().now())
    assert r.status_code == 200, r.content


def test_2fa_with_recovery_code_once(totp_user):
    code = totp_user.recovery_codes[0]
    _assert_pending(totp_user.login())
    r = totp_user.authenticate(code)
    assert r.status_code == 200, r.content
    cache.clear()
    _assert_pending(totp_user.login())
    r = totp_user.authenticate(code)
    assert r.status_code == 400, r.content
    # A different unused code still works.
    r = totp_user.authenticate(totp_user.recovery_codes[1])
    assert r.status_code == 200, r.content


def test_pending_flow_expires(totp_user):
    with freeze_time() as frozen:
        _assert_pending(totp_user.login())
        frozen.tick(getattr(settings, "ACCOUNT_LOGIN_TIMEOUT", 900) + 1)
        r = totp_user.authenticate(totp_user.totp().now())
    assert r.status_code in (401, 409), r.content
    assert not any(f.get("id") == "mfa_authenticate" for f in r.json()["data"].get("flows", []))
    assert r.json()["meta"]["is_authenticated"] is None
    assert [f["id"] for f in r.json()["data"]["flows"]] == ["login", "signup"]


def test_user_without_mfa_logs_in_directly(mfa_user, client_kind):
    # The fixture itself logged a user without TOTP in with 200; check payload.
    cache.clear()
    user = h.get_user_factory()(password=MFA_USER_PASSWORD)
    client = Client()
    r = client.post(
        _url(client_kind, LOGIN),
        {"email": user.email, "password": MFA_USER_PASSWORD},
        format="json",
    )
    assert r.status_code == 200, r.content
    assert r.json()["meta"]["is_authenticated"] is True
    if client_kind == "app":
        assert r.json()["meta"]["access_token"]
        assert r.json()["meta"]["refresh_token"]


@pytest.fixture
def google_app():
    app = SocialApp.objects.create(
        provider="google", name="Google", client_id="google-client-id", secret="s"  # NOSONAR
    )
    site, _ = Site.objects.get_or_create(id=1, defaults={"domain": "testserver", "name": "t"})
    app.sites.add(site)
    return app


@patch("allauth.socialaccount.providers.google.views._verify_and_decode")
def test_google_token_login_requires_mfa(mock_verify, totp_user, google_app):
    SocialAccount.objects.create(user=totp_user.user, provider="google", uid="google-user-id-123")
    mock_verify.return_value = {
        "sub": "google-user-id-123",
        "email": totp_user.user.email,
        "email_verified": True,
        "name": "G U",
    }
    payload = {
        "provider": "google",
        "process": "login",
        "token": {"client_id": "google-client-id", "id_token": "valid"},
    }
    r = totp_user.post("auth/provider/token", payload)
    _assert_pending(r)
    meta = r.json()["meta"]
    assert "access_token" not in meta
    if totp_user.client_kind == "app":
        assert meta["session_token"]
        headers = {"HTTP_X_SESSION_TOKEN": meta["session_token"]}
    else:
        headers = {}
    r = totp_user.post(AUTHENTICATE, {"code": totp_user.totp().now()}, headers)
    assert r.status_code == 200, r.content
    if totp_user.client_kind == "app":
        assert r.json()["meta"]["access_token"]

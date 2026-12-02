"""MFA v2 spike experiments (D9). Each test records an observed answer in findings.md.

Tests marked ``xfail(strict=True)`` encode a "not supported" answer: they assert what we
*hoped* would work, so a future allauth change that flips the answer fails loudly.
"""

import importlib
import re
import sys
import types
from contextlib import contextmanager

import pyotp
import pytest
from allauth.mfa.adapter import get_adapter
from allauth.mfa.models import Authenticator
from allauth.mfa.recovery_codes.internal.auth import RecoveryCodes
from django.conf import settings
from django.core import mail
from django.core.cache import cache
from django.test import override_settings
from django.urls import clear_url_caches, include, path
from trench.models import MFAMethod

from baseapp_core.tests.fixtures import Client

from .conftest import (
    AUTHENTICATE,
    LOGIN,
    MFA_USER_PASSWORD,
    TotpUser,
    _url,
)

pytestmark = pytest.mark.django_db


@contextmanager
def headless_urls(**overrides):
    """Apply settings and rebuild the headless URLconf.

    allauth builds some routes (``auth/2fa/trust``, ``auth/code/request``) at import time
    from settings, so a plain ``override_settings`` does not add them.
    """
    import allauth.headless.urls as headless
    import allauth.mfa.base.urls
    import allauth.mfa.urls
    import allauth.urls
    import testproject.urls as project_urls

    # Headed `mfa_trust` is only mounted when MFA_TRUST_ENABLED at import time.
    reloadable = [allauth.mfa.base.urls, allauth.mfa.urls, allauth.urls, headless]

    try:
        with override_settings(**overrides):
            for module in reloadable:
                importlib.reload(module)
            urlconf = types.ModuleType("spike_urlconf")
            # Ours first (rebuilt headless routes); the project URLconf follows so headed
            # `reverse("mfa_authenticate")` etc. still resolve.
            urlconf.urlpatterns = [
                path("v1/_allauth/", include("allauth.headless.urls")),
                path("accounts/", include("allauth.urls")),
                *project_urls.urlpatterns,
            ]
            sys.modules["spike_urlconf"] = urlconf
            with override_settings(ROOT_URLCONF="spike_urlconf"):
                clear_url_caches()
                yield
    finally:
        # Runs after the settings overrides are undone, even if the body raised.
        sys.modules.pop("spike_urlconf", None)
        for module in reloadable:
            importlib.reload(module)
        clear_url_caches()


def _flow_ids(r):
    return [f["id"] for f in r.json().get("data", {}).get("flows", [])]


def _pending(r, flow_id):
    return [f for f in r.json()["data"]["flows"] if f["id"] == flow_id and f.get("is_pending")]


def test_trench_secret_migrates_to_allauth(mfa_user):
    """A trench TOTP secret re-encrypted into an allauth Authenticator keeps working."""
    user = mfa_user.user
    secret = pyotp.random_base32()
    MFAMethod.objects.create(user=user, name="app", secret=secret, is_active=True, is_primary=True)
    Authenticator.objects.create(
        user=user,
        type=Authenticator.Type.TOTP,
        data={"secret": get_adapter().encrypt(secret)},
    )
    RecoveryCodes.activate(user)
    cache.clear()

    tu = TotpUser(user, mfa_user.client_kind, secret, [])
    r = tu.login()
    assert r.status_code == 401, r.content
    assert _pending(r, "mfa_authenticate")
    r = tu.authenticate(pyotp.TOTP(secret).now())
    assert r.status_code == 200, r.content
    assert r.json()["meta"]["is_authenticated"] is True
    print("MIGRATION", mfa_user.client_kind, r.status_code, r.json()["data"]["methods"])


def test_trust_under_app_client(request, totp_user, client_kind):
    """MFA_TRUST_ENABLED: is `auth/2fa/trust` available and does it skip MFA next login?"""
    if client_kind == "app":
        request.applymarker(
            pytest.mark.xfail(
                strict=True,
                reason="allauth 65.14: auth/2fa/trust is browser-only (cookie based); "
                "TrustStage skips the app client",
            )
        )
    with headless_urls(MFA_TRUST_ENABLED=True):
        r = totp_user.login()
        assert _pending(r, "mfa_authenticate"), r.content
        r = totp_user.authenticate(totp_user.totp().now())
        print("TRUST", client_kind, "after-2fa", r.status_code, _flow_ids(r), r.json().get("meta"))
        cache.clear()
        trust = totp_user.post("auth/2fa/trust", {"trust": True}, totp_user.session_headers)
        print("TRUST", client_kind, "trust-call", trust.status_code, trust.content[:300])
        assert trust.status_code == 200, trust.content

        cache.clear()
        cookies = totp_user.client.cookies
        trusted_cookie = cookies.get("mfa_trusted")
        print("TRUST", client_kind, "cookie", bool(trusted_cookie))
        second = Client()
        if trusted_cookie:
            second.cookies["mfa_trusted"] = trusted_cookie.value
        r2 = second.post(
            _url(client_kind, LOGIN),
            {"email": totp_user.user.email, "password": MFA_USER_PASSWORD},
            format="json",
        )
        print("TRUST", client_kind, "second-login", r2.status_code, _flow_ids(r2))
        assert r2.status_code == 200, r2.content


def test_trust_route_absent_for_app_client(totp_user, client_kind):
    """Non-xfail pin: `auth/2fa/trust` is not routed for the app client, even with trust on."""
    if client_kind != "app":
        pytest.skip("app client only")
    with headless_urls(MFA_TRUST_ENABLED=True):
        r = totp_user.post("auth/2fa/trust", {"trust": True}, totp_user.session_headers)
        print("TRUST app route", r.status_code, r.get("Location"))
        assert r.status_code in (301, 404)
        if r.status_code == 301:
            # APPEND_SLASH redirect to `.../trust/`; the slash path must be a 404.
            assert r["Location"].endswith("auth/2fa/trust/")
            r2 = totp_user.client.post(r["Location"], {"trust": True}, format="json")
            print("TRUST app route after redirect", r2.status_code)
            assert r2.status_code == 404


def test_login_by_code_then_totp(totp_user, client_kind):
    """D18: login-by-code for a user with TOTP; what does confirm return?"""
    with headless_urls(ACCOUNT_LOGIN_BY_CODE_ENABLED=True):
        client = Client()
        r = client.post(_url(client_kind, "auth/code/request"), {"email": totp_user.user.email}, format="json")
        print("LBC", client_kind, "request", r.status_code, r.content[:400])
        assert r.status_code == 401, r.content
        headers = {}
        if client_kind == "app":
            headers = {"HTTP_X_SESSION_TOKEN": r.json()["meta"]["session_token"]}
        assert len(mail.outbox) >= 1
        body = mail.outbox[-1].body
        print("LBC mail body", body)
        code = re.search(r"\b([A-Z0-9]{6})\b", body.split("code")[-1] if "code" in body else body).group(1)
        r = client.post(_url(client_kind, "auth/code/confirm"), {"code": code}, format="json", **headers)
        print("LBC", client_kind, "confirm", r.status_code, r.content[:600])
        assert r.status_code == 401, r.content
        assert _pending(r, "mfa_authenticate"), "login-by-code does not require TOTP afterwards"


@pytest.mark.skipif(
    "allauth.usersessions" not in settings.INSTALLED_APPS,
    reason="needs allauth.usersessions at startup: run with --ds=testproject.settings_spike_usersessions",
)
def test_usersession_end_kills_jwt(mfa_user):
    if mfa_user.client_kind != "app":
        pytest.skip("JWT is app-client only")
    bearer = lambda tok: {"HTTP_AUTHORIZATION": f"Bearer {tok}"}  # noqa: E731
    # Session A (the one we will kill) and session B (the "other device" that ends it).
    a_headers, a_refresh = mfa_user.headers, mfa_user.refresh_token
    a_access = a_headers["HTTP_AUTHORIZATION"].split()[1]
    cache.clear()
    client_b = Client()
    rb = client_b.post(
        _url("app", LOGIN),
        {"email": mfa_user.user.email, "password": MFA_USER_PASSWORD},
        format="json",
    )
    assert rb.status_code == 200, rb.content
    b_access = rb.json()["meta"]["access_token"]

    sessions = client_b.get(_url("app", "auth/sessions"), **bearer(b_access))
    print("US list", sessions.status_code, sessions.json())
    assert sessions.status_code == 200
    a_id = [s["id"] for s in sessions.json()["data"] if not s["is_current"]][0]

    assert client_b.get("/v1/users/me", **bearer(a_access)).status_code == 200
    d = client_b.delete(_url("app", "auth/sessions"), {"sessions": [a_id]}, format="json", **bearer(b_access))
    print("US delete", d.status_code, d.content[:300])
    assert d.status_code == 200

    me = client_b.get("/v1/users/me", **bearer(a_access))
    print("US old access on /v1/users/me", me.status_code, me.content[:200])
    ref = client_b.post(_url("app", "tokens/refresh"), {"refresh_token": a_refresh}, format="json")
    print("US refresh of ended session", ref.status_code, ref.content[:200])
    assert me.status_code == 401
    assert ref.status_code in (400, 401)
    # B is unaffected.
    assert client_b.get("/v1/users/me", **bearer(b_access)).status_code == 200

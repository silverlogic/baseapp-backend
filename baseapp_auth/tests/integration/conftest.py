from dataclasses import dataclass

import pyotp
import pytest
from django.core.cache import cache

import baseapp_auth.tests.helpers as h
from baseapp_core.tests.fixtures import Client

MFA_USER_PASSWORD = "testpassword123"  # NOSONAR


@dataclass
class MFAUser:
    """A user logged in through allauth headless, with the client/headers to reuse."""

    user: object
    client_kind: str
    client: Client
    headers: dict
    password: str = MFA_USER_PASSWORD
    refresh_token: str = ""

    def __iter__(self):
        return iter((self.user, self.headers))

    def url(self, path: str) -> str:
        return f"/v1/_allauth/{self.client_kind}/v1/{path}"

    def request(self, method: str, path: str, data=None):
        return getattr(self.client, method)(self.url(path), data, format="json", **self.headers)


@pytest.fixture(params=["app", "browser"])
def client_kind(request) -> str:
    return request.param


@pytest.fixture
def mfa_user(client_kind):
    """User logged in via headless `client_kind` ("app" or "browser").

    Unpacks as `(user, auth_headers)`. `auth_headers` are Django-test-client extras
    (e.g. HTTP_AUTHORIZATION) to pass to requests; for the browser client they are
    empty because the session cookie lives on `.client`.
    """
    # allauth rate-limits login per IP in the cache; reset it so repeated fixture logins
    # (and other tests that log in) are not throttled with 429.
    cache.clear()
    user = h.get_user_factory()(password=MFA_USER_PASSWORD)
    client = Client()
    r = client.post(
        f"/v1/_allauth/{client_kind}/v1/auth/login",
        {"email": user.email, "password": MFA_USER_PASSWORD},
        format="json",
    )
    assert r.status_code == 200, r.content
    headers = {}
    refresh_token = ""
    if client_kind == "app":
        meta = r.json()["meta"]
        headers = {"HTTP_AUTHORIZATION": f"Bearer {meta['access_token']}"}
        refresh_token = meta["refresh_token"]
    yield MFAUser(
        user=user,
        client_kind=client_kind,
        client=client,
        headers=headers,
        refresh_token=refresh_token,
    )
    cache.clear()


TOTP = "account/authenticators/totp"
RECOVERY = "account/authenticators/recovery-codes"
LOGIN = "auth/login"
AUTHENTICATE = "auth/2fa/authenticate"


def _url(kind, path):
    return f"/v1/_allauth/{kind}/v1/{path}"


class TotpUser:
    def __init__(self, user, client_kind, secret, recovery_codes):
        self.user = user
        self.client_kind = client_kind
        self.secret = secret
        self.recovery_codes = recovery_codes
        self.client = Client()
        self.session_headers = {}

    def totp(self):
        return pyotp.TOTP(self.secret)

    def post(self, path, data=None, headers=None):
        return self.client.post(
            _url(self.client_kind, path), data, format="json", **(headers or {})
        )

    def login(self):
        """Fresh client + password login; returns the (pending) response."""
        self.client = Client()
        r = self.post(LOGIN, {"email": self.user.email, "password": MFA_USER_PASSWORD})
        self.session_headers = {}
        if self.client_kind == "app" and "session_token" in r.json().get("meta", {}):
            self.session_headers = {"HTTP_X_SESSION_TOKEN": r.json()["meta"]["session_token"]}
        return r

    def authenticate(self, code):
        return self.post(AUTHENTICATE, {"code": code}, self.session_headers)


@pytest.fixture
def totp_user(mfa_user, client_kind):
    """A user with active TOTP + recovery codes, not logged in."""
    r = mfa_user.request("get", TOTP)
    secret = r.json()["meta"]["secret"]
    r = mfa_user.request("post", TOTP, {"code": pyotp.TOTP(secret).now()})
    assert r.status_code == 200, r.content
    codes = mfa_user.request("get", RECOVERY).json()["data"]["unused_codes"]
    assert len(codes) == 8
    cache.clear()
    return TotpUser(mfa_user.user, client_kind, secret, codes)



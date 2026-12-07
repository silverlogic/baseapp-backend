from collections.abc import Iterator
from dataclasses import dataclass

import pytest
from django.core.cache import cache
from django.http import HttpResponse

import baseapp_auth.tests.helpers as h
from baseapp_core.tests.fixtures import Client

HEADLESS_USER_PASSWORD = "testpassword123"  # NOSONAR


@dataclass
class HeadlessUser:
    """A user logged in through allauth headless, with the client and headers to reuse."""

    user: object
    client_kind: str
    client: Client
    headers: dict
    password: str = HEADLESS_USER_PASSWORD
    refresh_token: str = ""

    def url(self, path: str) -> str:
        return f"/v1/_allauth/{self.client_kind}/v1/{path}"

    def request(self, method: str, path: str, data: dict | None = None) -> HttpResponse:
        return getattr(self.client, method)(self.url(path), data, format="json", **self.headers)


@pytest.fixture(params=["app", "browser"])
def client_kind(request: pytest.FixtureRequest) -> str:
    return request.param


@pytest.fixture
def headless_user(client_kind: str) -> Iterator[HeadlessUser]:
    """User logged in via headless `client_kind` ("app" or "browser").

    `headers` are Django-test-client extras (HTTP_AUTHORIZATION) for the app client; the
    browser client keeps its session cookie on `client`, so its headers are empty.
    """
    # allauth rate-limits login per IP in the cache; reset it so repeated logins are not
    # throttled with 429.
    cache.clear()
    user = h.get_user_factory()(password=HEADLESS_USER_PASSWORD)
    client = Client()
    r = client.post(
        f"/v1/_allauth/{client_kind}/v1/auth/login",
        {"email": user.email, "password": HEADLESS_USER_PASSWORD},
        format="json",
    )
    assert r.status_code == 200, r.content
    headers = {}
    refresh_token = ""
    if client_kind == "app":
        meta = r.json()["meta"]
        headers = {"HTTP_AUTHORIZATION": f"Bearer {meta['access_token']}"}
        refresh_token = meta["refresh_token"]
    yield HeadlessUser(
        user=user,
        client_kind=client_kind,
        client=client,
        headers=headers,
        refresh_token=refresh_token,
    )
    cache.clear()

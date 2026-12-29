"""Every auth strategy's token must authenticate REST and GraphQL requests side by side.

The allauth headless strategy is the default, but clients on the SimpleJWT or DRF authtoken
strategies must keep working: their tokens may not be rejected by the allauth authentication
class before the class that understands them gets a chance.
"""

import pytest
from django.contrib.auth import get_user_model
from django.core.cache import cache

import baseapp_auth.tests.helpers as h

User = get_user_model()

UserFactory = h.get_user_factory()

pytestmark = pytest.mark.django_db

EMAIL = "strategy@example.com"
PASSWORD = "testpassword123"  # NOSONAR
ME_URL = "/v1/users/me"


@pytest.fixture(autouse=True)
def _reset_login_rate_limits() -> None:
    """allauth rate-limits logins per IP in the cache, which outlives each test: start clean."""
    cache.clear()


@pytest.fixture
def user() -> "User":
    return UserFactory(email=EMAIL, password=PASSWORD)  # NOSONAR


def test_allauth_access_token_authenticates_rest(client, user) -> None:
    r = client.post("/v1/_allauth/app/v1/auth/login", {"email": EMAIL, "password": PASSWORD})
    assert r.status_code == 200, r.content
    token = r.json()["meta"]["access_token"]

    r = client.get(ME_URL, HTTP_AUTHORIZATION=f"Bearer {token}")

    assert r.status_code == 200, r.content
    assert r.json()["email"] == user.email


def test_simplejwt_access_token_authenticates_rest(client, user) -> None:
    r = client.post("/v1/auth/jwt/login", {"email": EMAIL, "password": PASSWORD})
    assert r.status_code == 200, r.content
    token = r.json()["access"]

    r = client.get(ME_URL, HTTP_AUTHORIZATION=f"Bearer {token}")

    assert r.status_code == 200, r.content
    assert r.json()["email"] == user.email


def test_authtoken_authenticates_rest(client, user) -> None:
    r = client.post("/v1/auth/authtoken/login", {"email": EMAIL, "password": PASSWORD})
    assert r.status_code == 200, r.content
    token = r.json()["token"]

    r = client.get(ME_URL, HTTP_AUTHORIZATION=f"Token {token}")

    assert r.status_code == 200, r.content
    assert r.json()["email"] == user.email


def test_invalid_bearer_token_is_rejected(client, user) -> None:
    r = client.get(ME_URL, HTTP_AUTHORIZATION="Bearer not-a-token")

    assert r.status_code == 401


# GraphQL over HTTP: the testproject wires GRAPHQL_JWT_AUTHENTICATION_MIDDLEWARE (allauth, falling
# back to SimpleJWT) plus the core TokenAuthentication middleware, as a project would.

GRAPHQL_URL = "/graphql"
ME_QUERY = "{ me { id } }"


def _graphql_me(client, authorization: str | None = None) -> dict:
    headers = {"HTTP_AUTHORIZATION": authorization} if authorization else {}
    r = client.post(GRAPHQL_URL, {"query": ME_QUERY}, content_type="application/json", **headers)
    return r.json()


def _allauth_token(client) -> str:
    r = client.post("/v1/_allauth/app/v1/auth/login", {"email": EMAIL, "password": PASSWORD})
    assert r.status_code == 200, r.content
    return r.json()["meta"]["access_token"]


def _simplejwt_token(client) -> str:
    r = client.post("/v1/auth/jwt/login", {"email": EMAIL, "password": PASSWORD})
    assert r.status_code == 200, r.content
    return r.json()["access"]


def _authtoken(client) -> str:
    r = client.post("/v1/auth/authtoken/login", {"email": EMAIL, "password": PASSWORD})
    assert r.status_code == 200, r.content
    return r.json()["token"]


def test_allauth_access_token_authenticates_graphql(client, user) -> None:
    content = _graphql_me(client, f"Bearer {_allauth_token(client)}")

    assert "errors" not in content, content
    assert content["data"]["me"]["id"] == user.relay_id


def test_simplejwt_access_token_authenticates_graphql(client, user) -> None:
    content = _graphql_me(client, f"Bearer {_simplejwt_token(client)}")

    assert "errors" not in content, content
    assert content["data"]["me"]["id"] == user.relay_id


def test_authtoken_authenticates_graphql(client, user) -> None:
    content = _graphql_me(client, f"Token {_authtoken(client)}")

    assert "errors" not in content, content
    assert content["data"]["me"]["id"] == user.relay_id


@pytest.mark.parametrize("authorization", ["Bearer not-a-token", "Token deadbeef"])
def test_invalid_token_is_rejected_by_graphql(client, user, authorization) -> None:
    content = _graphql_me(client, authorization)

    assert content.get("errors"), content
    assert not (content.get("data") or {}).get("me")


def test_graphql_without_token_is_anonymous(client, user) -> None:
    content = _graphql_me(client)

    assert "errors" not in content, content
    assert content["data"]["me"] is None

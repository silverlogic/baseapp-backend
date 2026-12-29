"""Legacy auth endpoints log their deprecation, so operators can see who still calls them."""

import logging

import pytest
from django.contrib.auth import get_user_model

import baseapp_auth.tests.helpers as h

User = get_user_model()
UserFactory = h.get_user_factory()

pytestmark = pytest.mark.django_db

EMAIL = "legacy@example.com"
PASSWORD = "testpassword123"  # NOSONAR
LOGGER = "baseapp_auth.rest_framework.deprecation"


@pytest.fixture
def user() -> "User":
    return UserFactory(email=EMAIL, password=PASSWORD)  # NOSONAR


def _deprecation_logs(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == LOGGER]


@pytest.mark.parametrize(
    "url",
    ["/v1/auth/jwt/login", "/v1/auth/authtoken/login"],
)
def test_legacy_login_logs_deprecation(client, user, caplog, url) -> None:
    with caplog.at_level(logging.WARNING, logger=LOGGER), pytest.warns(DeprecationWarning):
        client.post(url, {"email": EMAIL, "password": PASSWORD})

    assert any(url in message for message in _deprecation_logs(caplog))


def test_legacy_jwt_refresh_logs_deprecation(client, user, caplog) -> None:
    refresh = client.post("/v1/auth/jwt/login", {"email": EMAIL, "password": PASSWORD}).json()[
        "refresh"
    ]

    with caplog.at_level(logging.WARNING, logger=LOGGER), pytest.warns(DeprecationWarning):
        client.post("/v1/auth/jwt/refresh", {"refresh": refresh})

    assert any("/v1/auth/jwt/refresh" in message for message in _deprecation_logs(caplog))


def test_legacy_register_logs_deprecation(client, caplog) -> None:
    payload = {
        "email": "new.legacy@example.com",
        "password": "Str0ng!Passw0rd",  # NOSONAR
        "first_name": "Legacy",
        "last_name": "User",
    }

    with caplog.at_level(logging.WARNING, logger=LOGGER), pytest.warns(DeprecationWarning):
        client.post("/v1/register", payload)

    assert any("/v1/register" in message for message in _deprecation_logs(caplog))

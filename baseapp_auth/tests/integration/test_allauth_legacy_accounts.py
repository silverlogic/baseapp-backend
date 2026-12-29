"""
Accounts created before AllAuth reached master have a Django-hashed password and BaseApp's own
``is_email_verified`` flag, but no allauth ``EmailAddress`` row. They must keep working after the
release without a password reset.
"""

from typing import Any

import pytest
from allauth.account.models import EmailAddress
from django.contrib.auth import get_user_model

import baseapp_auth.tests.helpers as h
from baseapp_auth.tests.mixins import ApiMixin

User = get_user_model()
UserFactory = h.get_user_factory()

pytestmark = pytest.mark.django_db

LEGACY_EMAIL = "legacy@example.com"
LEGACY_PASSWORD = "legacy-pass-123"  # NOSONAR


@pytest.fixture
def legacy_user() -> "User":
    user = UserFactory(email=LEGACY_EMAIL, password=LEGACY_PASSWORD, is_email_verified=True)
    EmailAddress.objects.filter(user=user).delete()
    return user


def login(client: Any, email: str = LEGACY_EMAIL, password: str = LEGACY_PASSWORD) -> Any:
    url = ApiMixin().reverse("headless:app:account:login")
    return client.post(url, {"email": email, "password": password})


def test_legacy_user_has_no_allauth_email_address(legacy_user) -> None:
    assert not EmailAddress.objects.filter(user=legacy_user).exists()


def test_legacy_user_logs_in_through_allauth(client, legacy_user) -> None:
    r = login(client)

    assert r.status_code == 200
    meta = r.json()["meta"]
    assert meta["is_authenticated"] is True
    assert meta["access_token"]


def test_legacy_user_keeps_verified_state(client, legacy_user) -> None:
    r = login(client)

    assert r.json()["meta"]["is_email_verified"] is True
    legacy_user.refresh_from_db()
    assert legacy_user.is_email_verified is True


def test_legacy_user_login_is_case_insensitive(client, legacy_user) -> None:
    r = login(client, email="Legacy@Example.com")

    assert r.status_code == 200


def test_legacy_user_receives_password_reset_email(client, legacy_user, mailoutbox) -> None:
    url = ApiMixin().reverse("headless:app:account:request_password_reset")
    r = client.post(url, {"email": LEGACY_EMAIL})

    assert r.status_code == 200
    assert len(mailoutbox) == 1
    assert mailoutbox[0].to == [LEGACY_EMAIL]

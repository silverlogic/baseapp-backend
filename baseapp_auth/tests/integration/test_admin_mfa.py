import pyotp
import pytest
from allauth.mfa.models import Authenticator
from allauth.mfa.totp.internal import auth as totp_auth
from django.core.cache import cache
from django.urls import reverse

import baseapp_auth.tests.helpers as h

UserFactory = h.get_user_factory()

pytestmark = pytest.mark.django_db

PASSWORD = "testpassword123"  # NOSONAR


@pytest.fixture(autouse=True)
def _enforce_admin_mfa(settings):
    settings.BASEAPP_AUTH_ADMIN_REQUIRE_MFA = True
    cache.clear()
    yield
    cache.clear()


@pytest.fixture
def staff_user():
    return UserFactory(email="staff@example.com", password=PASSWORD, is_staff=True, is_superuser=True)


def _add_totp(user) -> str:
    secret = totp_auth.generate_totp_secret()
    totp_auth.TOTP.activate(user, secret)
    return secret


def _allauth_login(client, user):
    """Real allauth login (records the login time, so reauthentication is not demanded)."""
    return client.post("/accounts/login/?next=/admin/", {"login": user.email, "password": PASSWORD})


def test_staff_without_totp_redirected(django_client, staff_user) -> None:
    django_client.force_login(staff_user)

    r = django_client.get("/admin/")

    assert r.status_code == 302
    assert r["Location"].startswith(reverse("mfa_activate_totp"))
    assert "next=/admin/" in r["Location"]


def test_staff_with_totp_allowed(django_client, staff_user) -> None:
    _add_totp(staff_user)
    django_client.force_login(staff_user)

    assert django_client.get("/admin/").status_code == 200


def test_setting_off_allows(django_client, staff_user, settings) -> None:
    settings.BASEAPP_AUTH_ADMIN_REQUIRE_MFA = False
    django_client.force_login(staff_user)

    assert django_client.get("/admin/").status_code == 200


def test_non_staff_unaffected(django_client) -> None:
    user = UserFactory(email="member@example.com", password=PASSWORD, is_staff=False)
    django_client.force_login(user)

    assert django_client.get("/accounts/email/").status_code == 200


def test_activate_page_not_looped(django_client, staff_user) -> None:
    _allauth_login(django_client, staff_user)

    r = django_client.get(reverse("mfa_activate_totp"))

    assert r.status_code == 200
    content = r.content.decode()
    assert "<svg" in content or "otpauth://" in content or "<img" in content


def test_admin_login_hits_mfa_stage(django_client, staff_user) -> None:
    _add_totp(staff_user)

    r = django_client.post(
        "/accounts/login/?next=/admin/", {"login": staff_user.email, "password": PASSWORD}
    )

    assert r.status_code == 302
    assert r["Location"].startswith(reverse("mfa_authenticate"))
    page = django_client.get(r["Location"])
    assert page.status_code == 200


def test_admin_login_with_totp_code_reaches_admin(django_client, staff_user) -> None:
    secret = _add_totp(staff_user)
    r = django_client.post(
        "/accounts/login/?next=/admin/", {"login": staff_user.email, "password": PASSWORD}
    )

    r = django_client.post(r["Location"], {"code": pyotp.TOTP(secret).now()})

    assert r.status_code == 302
    assert r["Location"] == "/admin/"
    assert django_client.get("/admin/").status_code == 200


def test_enrollment_then_admin_allowed(django_client, staff_user) -> None:
    r = _allauth_login(django_client, staff_user)
    assert r.status_code == 302
    r = django_client.get("/admin/")
    assert r.status_code == 302 and r["Location"].startswith(reverse("mfa_activate_totp"))
    activate = django_client.get(r["Location"])
    assert activate.status_code == 200
    secret = activate.context["form"].secret

    r = django_client.post(r["Location"], {"code": pyotp.TOTP(secret).now()})

    assert r.status_code == 302
    assert Authenticator.objects.filter(user=staff_user, type=Authenticator.Type.TOTP).exists()
    assert django_client.get("/admin/").status_code == 200

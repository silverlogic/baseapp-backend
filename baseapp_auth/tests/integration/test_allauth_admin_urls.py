import pytest
from django.contrib.auth import get_user_model
from django.http import HttpResponse
from django.test import Client

import baseapp_auth.tests.helpers as h

User = get_user_model()
UserFactory = h.get_user_factory()

pytestmark = pytest.mark.django_db


@pytest.mark.parametrize(
    "admin_url,allauth_url",
    [
        ("/admin/login/", "/accounts/login/"),
        ("/admin/logout/", "/accounts/logout/"),
        ("/admin/password_change/", "/accounts/password/change/"),
    ],
)
def test_admin_auth_urls_redirect_to_allauth(django_client, admin_url, allauth_url) -> None:
    r = django_client.get(f"{admin_url}?next=/admin/")

    assert r.status_code in (301, 302)
    assert r["Location"].startswith(allauth_url)
    assert "next=/admin/" in r["Location"]


def test_admin_password_change_done_redirects_to_admin_index(django_client) -> None:
    # Unanchored, ^admin/password_change/ also matched done/ and sent it back to the change form.
    r = django_client.get("/admin/password_change/done/")

    assert r.status_code in (301, 302)
    assert r["Location"] == "/admin/"


def test_allauth_login_page_renders(django_client) -> None:
    r = django_client.get("/accounts/login/")

    assert r.status_code == 200
    assert "account/login.html" in [t.name for t in r.templates]


def test_staff_can_log_in_to_admin_through_allauth(django_client) -> None:
    password = "testpassword123"  # NOSONAR
    UserFactory(email="staff@example.com", password=password, is_staff=True, is_superuser=True)

    r = django_client.post(
        "/accounts/login/?next=/admin/",
        {"login": "staff@example.com", "password": password},
    )

    assert r.status_code == 302
    assert r["Location"] == "/admin/"
    assert django_client.get("/admin/").status_code == 200


PASSWORD = "testpassword123"  # NOSONAR
OFF_SITE_NEXT = ["https://evil.com/x", "//evil.com/x", "https://evil.com"]


@pytest.fixture
def staff_user() -> "User":
    return UserFactory(
        email="staff@example.com", password=PASSWORD, is_staff=True, is_superuser=True
    )


@pytest.fixture
def non_staff_user() -> "User":
    return UserFactory(email="member@example.com", password=PASSWORD, is_staff=False)


def _allauth_login(
    client: Client, user: "User", next_url: str, entry: str = "/accounts/login/"
) -> HttpResponse:
    """POST the allauth login form, entering through `entry` (allauth or the admin URL)."""
    login_url = f"{entry}?next={next_url}"
    if entry.startswith("/admin/"):
        r = client.get(login_url)
        assert r.status_code == 302
        login_url = r["Location"]
        assert login_url.startswith("/accounts/login/")
    return client.post(login_url, {"login": user.email, "password": PASSWORD})


# ALLOWED_HOSTS is ["*"] in the test settings, as in the templates: allauth would trust any host.
@pytest.mark.parametrize("entry", ["/accounts/login/", "/admin/login/"])
@pytest.mark.parametrize("next_url", OFF_SITE_NEXT)
def test_login_ignores_off_site_next(django_client, staff_user, entry, next_url) -> None:
    r = _allauth_login(django_client, staff_user, next_url, entry)

    assert r.status_code == 302
    assert r["Location"] == "/admin/"


@pytest.mark.parametrize("entry", ["/accounts/login/", "/admin/login/"])
def test_login_follows_same_site_next(django_client, staff_user, entry) -> None:
    r = _allauth_login(django_client, staff_user, "/admin/users/", entry)

    assert r.status_code == 302
    assert r["Location"] == "/admin/users/"


def test_signed_in_user_is_not_sent_off_site_by_next(django_client, staff_user) -> None:
    django_client.force_login(staff_user)

    r = django_client.get("/accounts/login/?next=https://evil.com/x")

    assert r.status_code == 302
    assert "evil.com" not in r["Location"]


def test_adapter_is_safe_url_ignores_wildcard_allowed_host(rf, settings) -> None:
    from allauth.core import context

    from baseapp_auth.allauth.account.adapter import AccountAdapter

    settings.ALLOWED_HOSTS = ["*", ".example.org"]
    adapter = AccountAdapter()
    with context.request_context(rf.get("/", HTTP_HOST="testserver")):
        assert adapter.is_safe_url("/admin/")
        assert adapter.is_safe_url("http://testserver/admin/")
        assert adapter.is_safe_url("http://app.example.org/x")
        assert not adapter.is_safe_url("https://evil.com/x")
        assert not adapter.is_safe_url("//evil.com/x")
        assert not adapter.is_safe_url("")


def test_signed_in_non_staff_user_gets_admin_not_authorized_page(
    django_client, non_staff_user
) -> None:
    django_client.force_login(non_staff_user)

    r = django_client.get("/admin/login/?next=/admin/")

    assert r.status_code == 200
    assert "admin/login.html" in [t.name for t in r.templates]
    assert "not authorized to access this page" in r.content.decode()


def test_non_staff_sign_in_through_admin_does_not_loop(django_client, non_staff_user) -> None:
    r = _allauth_login(django_client, non_staff_user, "/admin/", "/admin/login/")
    assert r.status_code == 302

    r = django_client.get(r["Location"], follow=True)

    assert r.status_code == 200
    assert len(r.redirect_chain) <= 2
    assert "not authorized to access this page" in r.content.decode()


def test_anonymous_admin_login_still_redirects_to_allauth(django_client) -> None:
    r = django_client.get("/admin/login/?next=/admin/")

    assert r.status_code == 302
    assert r["Location"].startswith("/accounts/login/")

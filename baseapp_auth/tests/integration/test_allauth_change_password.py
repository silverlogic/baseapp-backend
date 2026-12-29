from unittest import mock

import pytest
from django.core.cache import cache

from baseapp_auth.tests.factories import PasswordValidationFactory
from baseapp_auth.tests.integration.conftest import HeadlessUser
from baseapp_core.tests.fixtures import Client

CHANGE = "account/password/change"
NEW_PASSWORD = "N3w-Strong!pass"  # NOSONAR
# Passes Django's default validators but has no special character (the DB rule requires one).
NO_SPECIAL_PASSWORD = "NewStrongpass1234"  # NOSONAR

pytestmark = pytest.mark.django_db


class TestAllauthChangePassword:
    def test_change_password_success(self, headless_user: HeadlessUser) -> None:
        r = headless_user.request(
            "post",
            CHANGE,
            {"current_password": headless_user.password, "new_password": NEW_PASSWORD},
        )
        assert r.status_code == 200, r.content
        headless_user.user.refresh_from_db()
        assert headless_user.user.check_password(NEW_PASSWORD)

    def test_change_password_wrong_current(self, headless_user: HeadlessUser) -> None:
        r = headless_user.request(
            "post", CHANGE, {"current_password": "wrong-password", "new_password": NEW_PASSWORD}
        )
        assert r.status_code == 400
        error = r.json()["errors"][0]
        assert error["param"] == "current_password"
        assert error["code"] == "enter_current_password"

    def test_change_password_db_rule_applies(self, headless_user: HeadlessUser) -> None:
        PasswordValidationFactory()
        r = headless_user.request(
            "post",
            CHANGE,
            {"current_password": headless_user.password, "new_password": NO_SPECIAL_PASSWORD},
        )
        assert r.status_code == 400, r.content
        assert r.json()["errors"][0]["param"] == "new_password"
        headless_user.user.refresh_from_db()
        assert headless_user.user.check_password(headless_user.password)

    def test_change_password_anonymous(self, client_kind: str) -> None:
        r = Client().post(
            f"/v1/_allauth/{client_kind}/v1/{CHANGE}",
            {"current_password": "x", "new_password": NEW_PASSWORD},
            format="json",
        )
        assert r.status_code == 401

    def test_session_survives_change(self, headless_user: HeadlessUser) -> None:
        r = headless_user.request(
            "post",
            CHANGE,
            {"current_password": headless_user.password, "new_password": NEW_PASSWORD},
        )
        assert r.status_code == 200, r.content

        if headless_user.client_kind == "app":
            meta = r.json()["meta"]
            assert meta["access_token"]
            assert meta["refresh_token"]
            # The password change cycles the session key: the new pair works, the old one does not.
            r = headless_user.client.get(
                headless_user.url("auth/session"),
                HTTP_AUTHORIZATION=f"Bearer {meta['access_token']}",
            )
            assert r.status_code == 200, r.content
            assert r.json()["meta"]["is_authenticated"] is True
            r = headless_user.client.post(
                "/v1/_allauth/app/v1/tokens/refresh",
                {"refresh_token": meta["refresh_token"]},
                format="json",
            )
            assert r.status_code == 200, r.content
            assert r.json()["data"]["access_token"]
            r = headless_user.client.post(
                "/v1/_allauth/app/v1/tokens/refresh",
                {"refresh_token": headless_user.refresh_token},
                format="json",
            )
            assert r.status_code == 400
            r = headless_user.request("get", "auth/session")
            assert r.status_code == 401
        else:
            r = headless_user.request("get", "auth/session")
            assert r.status_code == 200, r.content
            assert r.json()["meta"]["is_authenticated"] is True

    def test_change_password_without_token_payload(self, headless_user: HeadlessUser) -> None:
        if headless_user.client_kind != "app":
            pytest.skip("token payload only applies to the app client")
        with mock.patch("baseapp_auth.allauth.headless_views.headless_settings") as settings:
            settings.TOKEN_STRATEGY.create_access_token_payload.return_value = None
            r = headless_user.request(
                "post",
                CHANGE,
                {"current_password": headless_user.password, "new_password": NEW_PASSWORD},
            )
        assert r.status_code == 200, r.content
        headless_user.user.refresh_from_db()
        assert headless_user.user.check_password(NEW_PASSWORD)
        assert "access_token" not in r.json()["meta"]

    def test_other_session_refresh_rejected_after_change(self, headless_user: HeadlessUser) -> None:
        if headless_user.client_kind != "app":
            pytest.skip("JWT refresh only applies to the app client")
        cache.clear()
        other = Client()
        r = other.post(
            "/v1/_allauth/app/v1/auth/login",
            {"email": headless_user.user.email, "password": headless_user.password},
            format="json",
        )
        assert r.status_code == 200, r.content
        other_refresh = r.json()["meta"]["refresh_token"]

        r = headless_user.request(
            "post",
            CHANGE,
            {"current_password": headless_user.password, "new_password": NEW_PASSWORD},
        )
        assert r.status_code == 200, r.content
        new_refresh = r.json()["meta"]["refresh_token"]

        # allauth 65.14 answers a stale-hash refresh with a 500 (its view does not handle the
        # ``None`` user), so assert rejection rather than a specific status.
        other.raise_request_exception = False
        r = other.post(
            "/v1/_allauth/app/v1/tokens/refresh", {"refresh_token": other_refresh}, format="json"
        )
        assert r.status_code >= 400
        assert b"access_token" not in r.content
        r = other.post(
            "/v1/_allauth/app/v1/tokens/refresh", {"refresh_token": new_refresh}, format="json"
        )
        assert r.status_code == 200, r.content


class TestAllauthSignupAppliesDbRule:
    def test_signup_applies_db_rule(self, client_kind: str) -> None:
        PasswordValidationFactory()
        r = Client().post(
            f"/v1/_allauth/{client_kind}/v1/auth/signup",
            {
                "email": "new-signup@example.com",
                "password": NO_SPECIAL_PASSWORD,
                "first_name": "Test",
                "last_name": "User",
            },
            format="json",
        )
        assert r.status_code == 400, r.content
        assert [e["param"] for e in r.json()["errors"]] == ["password"]

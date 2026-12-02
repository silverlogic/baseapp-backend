import pyotp
import pytest
from freezegun import freeze_time

pytestmark = pytest.mark.django_db

TOTP = "account/authenticators/totp"
RECOVERY = "account/authenticators/recovery-codes"
LIST = "account/authenticators"


def _setup_secret(mfa_user) -> str:
    r = mfa_user.request("get", TOTP)
    assert r.status_code == 404
    return r.json()["meta"]["secret"]


def _activate(mfa_user):
    secret = _setup_secret(mfa_user)
    r = mfa_user.request("post", TOTP, {"code": pyotp.TOTP(secret).now()})
    return secret, r


def _types(mfa_user) -> set:
    r = mfa_user.request("get", LIST)
    assert r.status_code == 200, r.content
    return {a["type"] for a in r.json()["data"]}


def test_totp_setup_returns_secret_and_url(mfa_user):
    r = mfa_user.request("get", TOTP)
    assert r.status_code == 404
    meta = r.json()["meta"]
    assert meta["secret"]
    assert meta["totp_url"].startswith("otpauth://totp/")


def test_activate_totp_with_valid_code(mfa_user):
    _, r = _activate(mfa_user)
    assert r.status_code == 200, r.content
    assert _types(mfa_user) == {"totp", "recovery_codes"}


def test_activate_totp_wrong_code(mfa_user):
    _setup_secret(mfa_user)
    r = mfa_user.request("post", TOTP, {"code": "000000"})
    assert r.status_code == 400
    assert any(e["param"] == "code" for e in r.json()["errors"])


def test_recovery_codes_count_is_8(mfa_user):
    _activate(mfa_user)
    r = mfa_user.request("get", RECOVERY)
    assert r.status_code == 200
    assert len(r.json()["data"]["unused_codes"]) == 8


def test_regenerate_recovery_codes(mfa_user):
    _activate(mfa_user)
    old = set(mfa_user.request("get", RECOVERY).json()["data"]["unused_codes"])
    r = mfa_user.request("post", RECOVERY)
    assert r.status_code == 200, r.content
    new = set(r.json()["data"]["unused_codes"])
    assert len(new) == 8
    assert old.isdisjoint(new)


def test_deactivate_totp(mfa_user):
    _activate(mfa_user)
    r = mfa_user.request("delete", TOTP)
    assert r.status_code == 200, r.content
    assert "totp" not in _types(mfa_user)


def test_activate_requires_reauth_when_stale(mfa_user):
    secret = _setup_secret(mfa_user)
    with freeze_time() as frozen:
        frozen.tick(301)
        if mfa_user.client_kind == "app":
            # The 300s access token expires with the reauth window; refresh it so the
            # request is authenticated but its login is still older than the window.
            rr = mfa_user.client.post(
                mfa_user.url("tokens/refresh"),
                {"refresh_token": mfa_user.refresh_token},
                format="json",
            )
            assert rr.status_code == 200, rr.content
            mfa_user.headers = {"HTTP_AUTHORIZATION": f"Bearer {rr.json()['data']['access_token']}"}
        r = mfa_user.request("post", TOTP, {"code": pyotp.TOTP(secret).now()})
        assert r.status_code == 401
        assert "reauthenticate" in [f["id"] for f in r.json()["data"]["flows"]]

        r = mfa_user.request("post", "auth/reauthenticate", {"password": mfa_user.password})
        assert r.status_code == 200, r.content

        r = mfa_user.request("post", TOTP, {"code": pyotp.TOTP(secret).now()})
        assert r.status_code == 200, r.content

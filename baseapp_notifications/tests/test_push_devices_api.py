import pytest
from push_notifications.models import APNSDevice, GCMDevice

from baseapp_core.tests.factories import UserFactory

pytestmark = pytest.mark.django_db

REGISTER_URL = "/v1/push-notifications/devices"


def unregister_url(registration_id: str) -> str:
    return f"/v1/push-notifications/devices/{registration_id}"


def test_register_ios_creates_device(client) -> None:
    user = UserFactory()
    client.force_authenticate(user)
    response = client.post(
        REGISTER_URL, {"platform": "ios", "registration_id": "tok-ios", "name": "iPhone"}
    )

    assert response.status_code == 200
    assert response.json() == {"registration_id": "tok-ios", "platform": "ios", "active": True}
    device = APNSDevice.objects.get(registration_id="tok-ios")
    assert device.active is True
    assert device.name == "iPhone"
    assert device.user == user


def test_register_android_creates_fcm_device(user_client) -> None:
    response = user_client.post(REGISTER_URL, {"platform": "android", "registration_id": "tok-and"})

    assert response.status_code == 200
    assert response.json()["platform"] == "android"
    device = GCMDevice.objects.get(registration_id="tok-and")
    assert device.cloud_message_type == "FCM"
    assert device.active is True


def test_register_is_idempotent(user_client) -> None:
    for _ in range(2):
        response = user_client.post(REGISTER_URL, {"platform": "ios", "registration_id": "tok"})
        assert response.status_code == 200

    assert APNSDevice.objects.filter(registration_id="tok").count() == 1


def test_register_moves_device_to_new_user(client) -> None:
    user_a, user_b = UserFactory(), UserFactory()
    client.force_authenticate(user_a)
    client.post(REGISTER_URL, {"platform": "ios", "registration_id": "shared"})
    client.force_authenticate(user_b)
    response = client.post(REGISTER_URL, {"platform": "ios", "registration_id": "shared"})

    assert response.status_code == 200
    devices = APNSDevice.objects.filter(registration_id="shared")
    assert devices.count() == 1
    assert devices.get().user == user_b


def test_register_collapses_preexisting_duplicates(client) -> None:
    user = UserFactory()
    APNSDevice.objects.create(registration_id="dup", user=UserFactory())
    APNSDevice.objects.create(registration_id="dup", user=UserFactory())
    client.force_authenticate(user)

    response = client.post(REGISTER_URL, {"platform": "ios", "registration_id": "dup"})

    assert response.status_code == 200
    assert APNSDevice.objects.filter(registration_id="dup").get().user == user


def test_register_reactivates_inactive_device(client) -> None:
    user = UserFactory()
    APNSDevice.objects.create(registration_id="tok", user=user, active=False)
    client.force_authenticate(user)

    response = client.post(REGISTER_URL, {"platform": "ios", "registration_id": "tok"})

    assert response.status_code == 200
    assert APNSDevice.objects.get(registration_id="tok").active is True


def test_register_requires_auth(client) -> None:
    response = client.post(REGISTER_URL, {"platform": "ios", "registration_id": "tok"})

    assert response.status_code == 401
    assert not APNSDevice.objects.exists()


def test_register_rejects_unknown_platform(user_client) -> None:
    response = user_client.post(REGISTER_URL, {"platform": "windows", "registration_id": "tok"})

    assert response.status_code == 400
    assert "platform" in response.json()


def test_register_rejects_blank_registration_id(user_client) -> None:
    response = user_client.post(REGISTER_URL, {"platform": "ios", "registration_id": ""})

    assert response.status_code == 400


def test_unregister_deletes_own_device(client) -> None:
    user = UserFactory()
    APNSDevice.objects.create(registration_id="mine", user=user)
    GCMDevice.objects.create(registration_id="mine", user=user, cloud_message_type="FCM")
    client.force_authenticate(user)

    response = client.delete(unregister_url("mine"))

    assert response.status_code == 204
    assert not APNSDevice.objects.filter(registration_id="mine").exists()
    assert not GCMDevice.objects.filter(registration_id="mine").exists()


def test_unregister_ignores_other_users_device(client) -> None:
    APNSDevice.objects.create(registration_id="theirs", user=UserFactory())
    client.force_authenticate(UserFactory())

    response = client.delete(unregister_url("theirs"))

    assert response.status_code == 204
    assert APNSDevice.objects.filter(registration_id="theirs").exists()


def test_unregister_unknown_is_204(user_client) -> None:
    response = user_client.delete(unregister_url("nope"))

    assert response.status_code == 204


def test_unregister_requires_auth(client) -> None:
    assert client.delete(unregister_url("tok")).status_code == 401

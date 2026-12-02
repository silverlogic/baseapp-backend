from unittest.mock import patch

import pytest
import swapper
from push_notifications.models import APNSDevice, GCMDevice, WebPushDevice, WNSDevice

from baseapp_core.tests.factories import UserFactory
from baseapp_notifications.tasks import send_push_notification

pytestmark = pytest.mark.django_db

Notification = swapper.load_model("notifications", "Notification")


def test_push_requires_description() -> None:
    with pytest.raises(Exception, match="push_description is required"):
        send_push_notification(UserFactory().id)


def test_push_to_web_only_user_sends_plain_message() -> None:
    user = UserFactory()
    WebPushDevice.objects.create(
        user=user, registration_id="https://push.example.com/1", p256dh="key", auth="auth"
    )

    with patch("push_notifications.models.WebPushDeviceQuerySet.send_message") as send:
        send_push_notification(user.id, push_title="Title", push_description="Body")

    send.assert_called_once_with(message="Body", extra=None)


def test_push_to_windows_only_user_sends_plain_message() -> None:
    user = UserFactory()
    WNSDevice.objects.create(user=user, registration_id="https://wns.example.com/1")

    with patch("push_notifications.models.WNSDeviceQuerySet.send_message") as send:
        send_push_notification(user.id, push_description="Body", extra={"a": 1})

    send.assert_called_once_with(message="Body", extra={"a": 1})


def test_push_title_only_changes_apple_and_android_payloads() -> None:
    user = UserFactory()
    APNSDevice.objects.create(user=user, registration_id="apns-1")
    GCMDevice.objects.create(user=user, registration_id="gcm-1", cloud_message_type="FCM")
    WNSDevice.objects.create(user=user, registration_id="https://wns.example.com/1")

    with (
        patch("push_notifications.models.APNSDeviceQuerySet.send_message") as apple,
        patch("push_notifications.models.GCMDeviceQuerySet.send_message") as android,
        patch("push_notifications.models.WNSDeviceQuerySet.send_message") as windows,
    ):
        send_push_notification(user.id, push_title="Title", push_description="Body")

    apple.assert_called_once_with(
        message={"title": "Title", "body": "Body"}, extra=None, sound="default", badge=0
    )
    android.assert_called_once_with("Body", title="Title", extra=None)
    windows.assert_called_once_with(message="Body", extra=None)


def test_push_without_title_sends_plain_message_to_apple_and_android() -> None:
    user = UserFactory()
    APNSDevice.objects.create(user=user, registration_id="apns-1")
    GCMDevice.objects.create(user=user, registration_id="gcm-1", cloud_message_type="FCM")

    with (
        patch("push_notifications.models.APNSDeviceQuerySet.send_message") as apple,
        patch("push_notifications.models.GCMDeviceQuerySet.send_message") as android,
    ):
        send_push_notification(user.id, push_description="Body")

    apple.assert_called_once_with(message="Body", extra=None, sound="default", badge=0)
    android.assert_called_once_with(message="Body", extra=None)


def test_inactive_devices_are_skipped() -> None:
    user = UserFactory()
    active = APNSDevice.objects.create(user=user, registration_id="apns-active", active=True)
    APNSDevice.objects.create(user=user, registration_id="apns-inactive", active=False)

    with patch("push_notifications.models.APNSDeviceQuerySet.send_message", autospec=True) as send:
        send_push_notification(user.id, push_description="Body")

    send.assert_called_once()
    assert list(send.call_args.args[0]) == [active]


def test_android_receives_channel_id_and_string_only_extra() -> None:
    user = UserFactory()
    GCMDevice.objects.create(user=user, registration_id="gcm-1", cloud_message_type="FCM")
    extra = {"notification_id": None, "verb": "COMMENTS.COMMENT_CREATED"}

    with patch("push_notifications.models.GCMDeviceQuerySet.send_message") as android:
        send_push_notification(
            user.id,
            push_title="T",
            push_description="Body",
            extra=extra,
            android_channel_id="social",
        )
        send_push_notification(
            user.id, push_description="Body", extra=extra, android_channel_id="social"
        )

    sent_extra = {"verb": "COMMENTS.COMMENT_CREATED"}
    android.assert_any_call("Body", title="T", extra=sent_extra, android_channel_id="social")
    android.assert_any_call(message="Body", extra=sent_extra, android_channel_id="social")


def test_android_channel_id_reaches_fcm_notification() -> None:
    from push_notifications.gcm import dict_to_fcm_message

    message = dict_to_fcm_message({"message": "Body", "verb": "x"}, android_channel_id="chats")

    assert message.android.notification.channel_id == "chats"


def test_push_failure_on_one_platform_does_not_block_others() -> None:
    user = UserFactory()
    APNSDevice.objects.create(user=user, registration_id="apns-1")
    GCMDevice.objects.create(user=user, registration_id="gcm-1", cloud_message_type="FCM")

    with (
        patch(
            "push_notifications.models.APNSDeviceQuerySet.send_message",
            side_effect=RuntimeError("apns not configured"),
        ),
        patch("push_notifications.models.GCMDeviceQuerySet.send_message") as gcm_send,
    ):
        send_push_notification(user.id, push_description="Body")

    gcm_send.assert_called_once()


def test_apns_push_plays_sound_and_sets_badge_to_unread_count() -> None:
    user, other = UserFactory.create_batch(2)
    APNSDevice.objects.create(user=user, registration_id="apns-1")
    for unread in (True, True, False):
        Notification.objects.create(recipient=user, actor=other, verb="event", unread=unread)
    Notification.objects.create(recipient=other, actor=user, verb="event", unread=True)

    with patch("push_notifications.models.APNSDeviceQuerySet.send_message") as apple:
        send_push_notification(user.id, push_title="T", push_description="Body")

    assert apple.call_args.kwargs["sound"] == "default"
    assert apple.call_args.kwargs["badge"] == 2

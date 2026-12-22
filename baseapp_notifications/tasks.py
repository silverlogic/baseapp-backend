import logging

import swapper
from celery import shared_task
from django.apps import apps
from django.utils.encoding import force_str

logger = logging.getLogger(__name__)


@shared_task
def send_push_notification(
    user_id,
    extra=None,
    push_title=None,
    push_description=None,
    level=None,
    android_channel_id=None,
    **kwargs,
) -> None:
    if not apps.is_installed("push_notifications"):
        return

    from push_notifications.models import (
        APNSDevice,
        GCMDevice,
        WebPushDevice,
        WNSDevice,
    )

    if not push_description:
        raise Exception("push_description is required")

    # Plain-text body shared by every device type. Built up front so users who only have
    # Windows or Web devices still get a message.
    message = force_str(push_description)

    # A failure on one platform (e.g. missing credentials) must not block the others.
    # send messages to all Apple devices
    apple_devices = APNSDevice.objects.filter(user__id=user_id, active=True)
    if apple_devices:
        apple_message = message
        if push_title:
            apple_message = {"title": force_str(push_title), "body": message}
        # iOS shows no badge and plays no sound unless the payload asks for them.
        Notification = swapper.load_model("notifications", "Notification")
        badge = Notification.objects.filter(recipient_id=user_id, unread=True).count()
        try:
            apple_devices.send_message(
                message=apple_message, extra=extra, sound="default", badge=badge
            )
        except Exception:
            logger.exception("Sending push to APNS devices of user %s failed", user_id)

    # send messages to all Android devices
    android_devices = GCMDevice.objects.filter(user__id=user_id, active=True)
    if android_devices:
        # FCM data values must be strings: firebase-admin rejects None.
        android_extra = (
            {key: value for key, value in extra.items() if value is not None}
            if isinstance(extra, dict)
            else extra
        )
        channel_kwargs = {"android_channel_id": android_channel_id} if android_channel_id else {}
        try:
            if push_title:
                android_devices.send_message(
                    message, title=push_title, extra=android_extra, **channel_kwargs
                )
            else:
                android_devices.send_message(message=message, extra=android_extra, **channel_kwargs)
        except Exception:
            logger.exception("Sending push to GCM devices of user %s failed", user_id)

    # TO DO: send messages to all Windows devices
    windows_devices = WNSDevice.objects.filter(user__id=user_id, active=True)
    if windows_devices:
        try:
            windows_devices.send_message(message=message, extra=extra)
        except Exception:
            logger.exception("Sending push to WNS devices of user %s failed", user_id)

    # TO DO: send messages to all Web devices
    web_devices = WebPushDevice.objects.filter(user__id=user_id, active=True)
    if web_devices:
        try:
            web_devices.send_message(message=message, extra=extra)
        except Exception:
            logger.exception("Sending push to Web devices of user %s failed", user_id)

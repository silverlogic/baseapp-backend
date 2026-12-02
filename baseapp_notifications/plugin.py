from typing import TYPE_CHECKING

from django.apps import apps

from baseapp_core.plugins.base import BaseAppPlugin, PackageSettings

if TYPE_CHECKING:
    from django.urls import URLPattern


class NotificationsPlugin(BaseAppPlugin):
    """
    The Notifications plugin is used to send notifications to users.
    It depends on the django-notifications-community package. But it must not activate the "notifications" app.
    """

    @property
    def name(self) -> str:
        return "baseapp_notifications"

    @property
    def package_name(self) -> str:
        return "baseapp_notifications"

    def get_settings(self) -> PackageSettings:
        return PackageSettings(
            django_extra_settings={
                "DJANGO_NOTIFICATIONS_CONFIG": {"USE_JSONFIELD": True},
            },
            # GraphQL
            graphql_mutations=[
                "baseapp_notifications.graphql.mutations.NotificationsMutations",
            ],
            graphql_subscriptions=[
                "baseapp_notifications.graphql.subscriptions.NotificationsSubscription",
            ],
            # Plugin deps
            required_packages=[],
            optional_packages=[
                {
                    "push_notifications": "Used for push notifications. See baseapp_notifications/README.md for more details.",
                },
            ],
            # URLs
            v1_urlpatterns=self.v1_urlpatterns,
        )

    @staticmethod
    def v1_urlpatterns(include, path, re_path) -> list["URLPattern"]:
        if not apps.is_installed("push_notifications"):
            return []

        from push_notifications.api.rest_framework import (
            APNSDeviceAuthorizedViewSet,
            GCMDeviceAuthorizedViewSet,
            WebPushDeviceAuthorizedViewSet,
            WNSDeviceAuthorizedViewSet,
        )

        from baseapp_notifications.rest_framework.views import (
            PushDeviceDetailView,
            PushDeviceView,
        )

        return [
            path(
                "push-notifications/devices",
                PushDeviceView.as_view(),
                name="push_device_register",
            ),
            re_path(
                r"^push-notifications/devices/(?P<registration_id>[^/]+)$",
                PushDeviceDetailView.as_view(),
                name="push_device_unregister",
            ),
            path(
                "push-notifications/apns",
                APNSDeviceAuthorizedViewSet.as_view({"post": "create"}),
                name="create_apns_device",
            ),
            path(
                "push-notifications/gcm",
                GCMDeviceAuthorizedViewSet.as_view({"post": "create"}),
                name="create_gcm_device",
            ),
            path(
                "push-notifications/wns",
                WNSDeviceAuthorizedViewSet.as_view({"post": "create"}),
                name="create_wns_device",
            ),
            path(
                "push-notifications/web",
                WebPushDeviceAuthorizedViewSet.as_view({"post": "create"}),
                name="create_web_device",
            ),
        ]

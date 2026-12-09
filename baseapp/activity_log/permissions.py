from django.apps import apps
from django.conf import settings
from django.contrib.auth.backends import BaseBackend

from baseapp_core.plugins import apply_if_installed

PERM_LIST_PROFILE_ROLE = "activity_log.list_profile_activitylog"


class ActivityLogPermissionsBackend(BaseBackend):
    # Permission constants
    PERM_LIST_ANY_VISIBILITY = "activity_log.list_activitylog_any_visibility"
    PERM_LIST_USER = "activity_log.list_user_activitylog"
    PERM_LIST_NODE = "activity_log.list_node_activitylog"
    PERM_VIEW = "activity_log.view_activitylog"
    PERM_VIEW_NODE_DATA = "activity_log.view_nodelogevent-data"
    PERM_VIEW_NODE_DIFF = "activity_log.view_nodelogevent-diff"
    if apps.is_installed("baseapp_profiles"):
        PERM_LIST_PROFILE = PERM_LIST_PROFILE_ROLE

    # Permissions that are always granted
    PUBLIC_PERMISSIONS = {
        PERM_LIST_USER,
        PERM_LIST_NODE,
        PERM_VIEW,
        PERM_VIEW_NODE_DIFF,
        *apply_if_installed(
            "baseapp_profiles",
            [PERM_LIST_PROFILE_ROLE],
        ),
    }

    def has_perm(self, user_obj, perm, obj=None) -> bool:
        # The diff of an event holds the changed values (a comment's body, for example), so a
        # project can make it superuser-only. Defaults to public, as before; flipping the default
        # is a breaking change pending a maintainer decision (see the README).
        if perm == self.PERM_VIEW_NODE_DIFF and not getattr(
            settings, "BASEAPP_ACTIVITY_LOG_PUBLIC_NODE_DIFF", True
        ):
            return bool(user_obj.is_superuser)

        # Public permissions
        if perm in self.PUBLIC_PERMISSIONS:
            return True

        # Superuser-only permissions
        if perm in {
            self.PERM_LIST_ANY_VISIBILITY,
            self.PERM_VIEW_NODE_DATA,
            self.PERM_VIEW_NODE_DIFF,
        }:
            return bool(user_obj.is_superuser)

        return False

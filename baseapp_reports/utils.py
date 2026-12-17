from django.apps import apps
from django.contrib.auth import get_user_model


def is_self_report(user, target) -> bool:
    """
    Return whether `user` reporting `target` would be reporting themselves.

    That covers the user's own account, the profile they are acting as (when
    `baseapp_profiles` is installed), and content they authored — any target whose
    `user_id` is the user's or whose `profile_id` is their current profile's.
    """
    if isinstance(target, get_user_model()):
        return target.pk == user.pk

    if getattr(target, "user_id", None) == user.pk:
        return True

    if apps.is_installed("baseapp_profiles"):
        current_profile = getattr(user, "current_profile", None)
        if current_profile is not None:
            if getattr(target, "relay_id", None) == current_profile.relay_id:
                return True
            if getattr(target, "profile_id", None) == current_profile.pk:
                return True

    return False

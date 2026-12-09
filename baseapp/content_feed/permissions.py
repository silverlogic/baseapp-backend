import swapper
from django.apps import apps
from django.contrib.auth.backends import BaseBackend
from django.contrib.auth.models import AbstractBaseUser, AnonymousUser
from django.db.models import Model

ContentPost = swapper.load_model("baseapp_content_feed", "ContentPost")
REPORT_CONTENTPOST_PERMISSION = f"{ContentPost._meta.app_label}.report_contentpost"


def _is_post_author(user_obj: AbstractBaseUser, post: Model) -> bool:
    """Whether `user_obj` wrote `post`, as themselves or as their current profile."""
    if post.user_id == user_obj.pk:
        return True
    profile_id = getattr(post, "profile_id", None)
    current_profile = getattr(user_obj, "current_profile", None)
    return (
        profile_id is not None
        and current_profile is not None
        and (profile_id == current_profile.pk)
    )


class ContentFeedPermissionsBackend(BaseBackend):
    def has_perm(
        self, user_obj: AbstractBaseUser | AnonymousUser, perm: str, obj: Model | None = None
    ) -> bool | None:
        if perm == REPORT_CONTENTPOST_PERMISSION and isinstance(obj, ContentPost):
            # Anyone signed in can report a post, except their own.
            return (
                apps.is_installed("baseapp_reports")
                and user_obj.is_authenticated
                and not _is_post_author(user_obj, obj)
            )
        return None

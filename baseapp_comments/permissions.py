import swapper
from django.apps import apps
from django.contrib.auth.backends import BaseBackend

from .models import CommentStatus

Comment = swapper.load_model("baseapp_comments", "Comment")
app_label = Comment._meta.app_label


def _is_comments_enabled(obj) -> bool:
    from baseapp_core.plugins import shared_services

    if service := shared_services.get("commentable_metadata"):
        return service.is_comments_enabled(obj)
    return False


def _is_comment_author(user_obj, comment) -> bool:
    """Whether `user_obj` wrote `comment`, or it was posted as the profile they are acting as."""
    if comment.user_id is not None and comment.user_id == user_obj.id:
        return True
    current_profile = getattr(user_obj, "current_profile", None)
    profile_id = getattr(comment, "profile_id", None)
    return (
        current_profile is not None and profile_id is not None and profile_id == current_profile.pk
    )


class CommentsPermissionsBackend(BaseBackend):
    def has_perm(self, user_obj, perm, obj=None) -> bool | None:
        if perm in [f"{app_label}.add_comment", f"{app_label}.reply_comment"]:
            return user_obj.is_authenticated and _is_comments_enabled(obj)

        if perm == f"{app_label}.view_comment":
            if not obj:
                # Anyone can view a comment
                return True
            elif isinstance(obj, Comment):
                if obj.status == CommentStatus.PUBLISHED:
                    return True

                # Only users who has change permission can view unpublished comments
                return user_obj.has_perm(f"{app_label}.change_comment", obj)

        if perm in [f"{app_label}.change_comment", f"{app_label}.delete_comment"]:
            if isinstance(obj, Comment):
                if obj.target and not _is_comments_enabled(obj.target):
                    return False

                if user_obj.is_authenticated:
                    # Owner can change or delete their own comments
                    if obj.user_id == user_obj.id:
                        return True

                    # Anyone with permission can change and delete any comment
                    return user_obj.has_perm(perm)

        if perm == f"{app_label}.report_comment" and isinstance(obj, Comment):
            # Anyone signed in can report a comment, except their own
            return (
                apps.is_installed("baseapp_reports")
                and user_obj.is_authenticated
                and not _is_comment_author(user_obj, obj)
            )

        if perm == f"{app_label}.pin_comment" and obj is not None:
            # Anyone with permission can pin any comment
            return user_obj.has_perm(perm)

        if apps.is_installed("baseapp_profiles"):
            Profile = swapper.load_model("baseapp_profiles", "Profile")
            profile_app_label = Profile._meta.app_label
            if perm == f"{app_label}.add_comment_with_profile" and obj:
                return user_obj.has_perm(f"{profile_app_label}.use_profile", obj)

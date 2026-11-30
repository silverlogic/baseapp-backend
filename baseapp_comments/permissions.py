from typing import TYPE_CHECKING

import swapper
from django.apps import apps
from django.contrib.auth.backends import BaseBackend

from .models import CommentStatus

if TYPE_CHECKING:
    from django.contrib.auth.base_user import AbstractBaseUser
    from django.contrib.auth.models import AnonymousUser
    from django.db.models import Model

Comment = swapper.load_model("baseapp_comments", "Comment")
app_label = Comment._meta.app_label


def _is_comments_enabled(obj) -> bool:
    from baseapp_core.plugins import shared_services

    if service := shared_services.get("commentable_metadata"):
        return service.is_comments_enabled(obj)
    return False


def _is_comments_private(obj: "Model | None") -> bool:
    """The `is_comments_private` hook of the `commentable_metadata` service (`False` without it)."""
    from baseapp_core.plugins import shared_services

    if obj is None:
        return False
    if service := shared_services.get("commentable_metadata"):
        return service.is_comments_private(obj)
    return False


def _can_comments_be_private() -> bool:
    """Whether the registered `commentable_metadata` service overrides `is_comments_private`."""
    from baseapp_core.plugins import shared_services

    service = shared_services.get("commentable_metadata")
    if service is None:
        return False
    return not getattr(service.is_comments_private, "is_default_hook", False)


def get_root_target(obj: "Model | None") -> "Model | None":
    """Walk a comment up its `target` chain to the first target that is not a comment.

    A comment can be the target of other comments, so the comments of a comment belong to the
    root target's comments. Returns `obj` itself when it is not a comment, and `None` when the
    chain ends without a target (or loops).
    """
    seen: set = set()
    while isinstance(obj, Comment):
        if obj.pk in seen or not obj.target_document_id:
            return None
        seen.add(obj.pk)
        obj = obj.target
    return obj


class CommentsPermissionsBackend(BaseBackend):
    def has_perm(self, user_obj, perm, obj=None) -> bool | None:
        if perm in [f"{app_label}.add_comment", f"{app_label}.reply_comment"]:
            return self._can_add_comment(user_obj, obj)

        if perm in [f"{app_label}.view_target_comments", f"{app_label}.publish_comment_activity"]:
            return self._target_comments_perm(user_obj, perm, obj)

        if perm == f"{app_label}.view_comment":
            if not obj:
                # Anyone can view a comment
                return True
            elif isinstance(obj, Comment):
                # Loading the target costs up to two queries per comment (more for a comment
                # on a comment), so skip it when nothing can deny `view_target_comments`.
                if (
                    obj.target_document_id
                    and self.can_restrict_target_comments()
                    and not user_obj.has_perm(f"{app_label}.view_target_comments", obj.target)
                ):
                    return False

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

        if perm == f"{app_label}.pin_comment" and obj is not None:
            # Anyone with permission can pin any comment
            return user_obj.has_perm(perm)

        if apps.is_installed("baseapp_profiles"):
            Profile = swapper.load_model("baseapp_profiles", "Profile")
            profile_app_label = Profile._meta.app_label
            if perm == f"{app_label}.add_comment_with_profile" and obj:
                return user_obj.has_perm(f"{profile_app_label}.use_profile", obj)

    def can_restrict_target_comments(self) -> bool:
        """Whether `view_target_comments` / `publish_comment_activity` can be denied at all.

        `True` when the `commentable_metadata` service overrides `is_comments_private`, or when
        this backend is a subclass that overrides `has_perm`. Otherwise both are always granted,
        and `view_comment` doesn't load the comment's target. A subclass that overrides
        `has_perm` only for unrelated permissions can return `False` to save those queries.
        """
        return (
            type(self).has_perm is not CommentsPermissionsBackend.has_perm
            or _can_comments_be_private()
        )

    def _target_comments_perm(
        self, user_obj: "AbstractBaseUser | AnonymousUser", perm: str, obj: "Model | None"
    ) -> bool:
        """`view_target_comments` / `publish_comment_activity` on the target `obj`."""
        if isinstance(obj, Comment):
            if not self.can_restrict_target_comments():
                return True
            # The comments of a comment (its replies) belong to the root target. Ask again
            # with it, so every backend, including a project's subclass, only ever sees
            # non-comment targets for these permissions.
            return user_obj.has_perm(perm, get_root_target(obj))

        if perm == f"{app_label}.view_target_comments":
            # Read gate for the comments of a target (obj): its comments, its comments count,
            # node(id) of each comment and the comment subscription. Granted unless the
            # target's comments are private, which only users with `view_all_comments` (the
            # moderation permission) may read. The comments list and the subscription keep
            # applying BASEAPP_COMMENTS_CAN_ANONYMOUS_VIEW_COMMENTS on their own.
            if _is_comments_private(obj):
                return user_obj.has_perm(f"{app_label}.view_all_comments")
            return True

        # publish_comment_activity: whether creating, editing or pinning a comment on the
        # target (obj) is logged as a public activity in baseapp.activity_log. Never for a
        # target whose comments are private.
        return not _is_comments_private(obj)

    def _can_add_comment(
        self, user_obj: "AbstractBaseUser | AnonymousUser", obj: "Model | None"
    ) -> bool:
        """`add_comment` / `reply_comment` on `obj`, the target or the comment replied to."""
        if not (user_obj.is_authenticated and _is_comments_enabled(obj)):
            return False
        # Commenting on or replying to a comment returns it in the mutation payload
        # (`inReplyTo`, `target`), so it must be one the user can see.
        if isinstance(obj, Comment):
            return user_obj.has_perm(f"{app_label}.view_comment", obj)
        return True

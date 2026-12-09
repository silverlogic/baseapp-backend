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


def _is_comment_author(user_obj, comment) -> bool:
    """Whether `user_obj` wrote `comment`, or it was posted as the profile they are acting as."""
    if comment.user_id is not None and comment.user_id == user_obj.id:
        return True
    current_profile = getattr(user_obj, "current_profile", None)
    profile_id = getattr(comment, "profile_id", None)
    return (
        current_profile is not None and profile_id is not None and profile_id == current_profile.pk
    )


def _is_comments_private(obj: "Model | None") -> bool:
    """The `is_comments_private` hook of the `commentable_metadata` service (`False` without it)."""
    from baseapp_core.plugins import shared_services

    if obj is None:
        return False
    service = shared_services.get("commentable_metadata")
    hook = getattr(service, "is_comments_private", None)
    return bool(hook(obj)) if hook else False


def _can_comments_be_private() -> bool:
    """Whether the registered `commentable_metadata` service overrides `is_comments_private`."""
    from baseapp_core.plugins import shared_services

    service = shared_services.get("commentable_metadata")
    hook = getattr(service, "is_comments_private", None)
    return hook is not None and not getattr(hook, "is_default_hook", False)


# Deeper comment-on-comment chains are treated as unresolvable (and so as private).
MAX_TARGET_CHAIN_DEPTH = 32


def get_root_target(obj: "Model | None") -> "Model | None":
    """Walk a comment up its `target` chain to the first target that is not a comment.

    A comment can be the target of other comments, so the comments of a comment belong to the
    root target's comments. Returns `obj` itself when it is not a comment, and `None` when the
    chain can't be resolved: it ends without a target, its target object is gone, it loops, or it
    is deeper than `MAX_TARGET_CHAIN_DEPTH`.
    """
    seen: set[object] = set()
    while isinstance(obj, Comment):
        if obj.pk in seen or len(seen) >= MAX_TARGET_CHAIN_DEPTH or not obj.target_document_id:
            return None
        seen.add(obj.pk)
        obj = obj.target
    return obj


def is_comment_activity_public(user_obj: "AbstractBaseUser", target: "Model | None") -> bool:
    """`publish_comment_activity` on `target`, asked of the backends without Django's superuser
    shortcut: a superuser's note on a private target must stay private too.
    """
    from django.contrib.auth import get_backends
    from django.core.exceptions import PermissionDenied

    perm = f"{app_label}.publish_comment_activity"
    for backend in get_backends():
        if not hasattr(backend, "has_perm"):
            continue
        try:
            if backend.has_perm(user_obj, perm, target):
                return True
        except PermissionDenied:
            return False
    return False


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
                    and not user_obj.has_perm(f"{app_label}.view_target_comments", obj)
                ):
                    # Asked with the comment itself, which resolves to the same root target
                    # as its own target does, and fails closed when that can't be resolved.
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

    def can_restrict_target_comments(self) -> bool:
        """Whether `view_target_comments` / `publish_comment_activity` can be denied at all.

        `True` when the `commentable_metadata` service overrides `is_comments_private`, or for any
        subclass of this backend. Otherwise both are always granted, and `view_comment` doesn't
        load the comment's target. A subclass that never restricts either permission can return
        `False` to save those queries. A separate backend can't restrict them (Django grants a
        permission when any backend does), so it doesn't count.
        """
        return type(self) is not CommentsPermissionsBackend or _can_comments_be_private()

    def _target_comments_perm(
        self, user_obj: "AbstractBaseUser | AnonymousUser", perm: str, obj: "Model | None"
    ) -> bool:
        """`view_target_comments` / `publish_comment_activity` on the target `obj`."""
        if isinstance(obj, Comment):
            if not self.can_restrict_target_comments():
                return True
            # The comments of a comment (its replies) belong to the root target. This backend
            # asks again with it, so every backend, including a project's subclass, gets a
            # non-comment target to decide on.
            root = get_root_target(obj)
            if root is None:
                # An unresolvable chain (orphaned, looped, too deep) fails closed, like a
                # private target.
                if perm == f"{app_label}.view_target_comments":
                    return user_obj.has_perm(f"{app_label}.view_all_comments")
                return False
            if perm == f"{app_label}.publish_comment_activity":
                # Not `user_obj.has_perm`: its superuser shortcut would publish a superuser's
                # comment on a comment whose root target is private.
                return is_comment_activity_public(user_obj, root)
            return user_obj.has_perm(perm, root)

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

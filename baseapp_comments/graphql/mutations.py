import graphene
import swapper
from django import forms
from django.apps import apps
from django.conf import settings
from django.db.models import Model
from django.utils.translation import gettext_lazy as _
from graphene_django.forms.mutation import _set_errors_flag_to_context
from graphene_django.types import ErrorType
from graphql.error import GraphQLError

from baseapp_core.graphql import (
    RelayMutation,
    get_obj_from_relay_id,
    get_pk_from_relay_id,
    login_required,
)
from baseapp_core.plugins import shared_services

from ..permissions import is_comment_activity_public
from .object_types import CommentsInterface, viewable_comment

Comment = swapper.load_model("baseapp_comments", "Comment")
app_label = Comment._meta.app_label
CommentObjectType = Comment.get_graphql_object_type()


def _set_public_activity(info: graphene.ResolveInfo, verb: str, target: Model | None) -> None:
    """Log the mutation as a public activity, unless the target's comment activity is private.

    Call it only after the permission checks, so a refused mutation is never made public.
    """
    service = shared_services.get("activity_log")
    if not service:
        return
    if is_comment_activity_public(info.context.user, target):
        service.set_public_activity(verb=verb)
    else:
        # The activity log records one entry per request, so an earlier or later public
        # mutation in the same request must not make this one public.
        service.set_private_activity()


class CommentForm(forms.ModelForm):
    class Meta:
        model = Comment
        fields = ("body",)


class CommentCreate(RelayMutation):
    """Create a comment.

    To add writable fields of a swapped Comment model, subclass it with an Input that extends
    `CommentCreate.Input`, `Meta.name = "CommentCreatePayload"` (keeps the GraphQL type names) and a
    `get_form_class()` that returns a form with the extra fields (see the README).
    """

    comment = graphene.Field(CommentObjectType._meta.connection.Edge)

    class Input:
        target_object_id = graphene.ID(required=True)
        in_reply_to_id = graphene.ID(required=False)
        body = graphene.String(required=True)
        mentioned_profile_ids = graphene.List(graphene.ID, required=False)

        if apps.is_installed("baseapp_profiles"):
            profile_id = graphene.ID(required=False)

    @classmethod
    def get_form_class(cls) -> type[forms.ModelForm]:
        """The form that validates and saves the comment's writable fields."""
        return CommentForm

    @classmethod
    @login_required
    def mutate_and_get_payload(cls, root, info, **input) -> "CommentCreate":
        activity_name = f"{app_label}.add_comment"

        target = get_obj_from_relay_id(info, input.get("target_object_id"))

        if not info.context.user.has_perm(activity_name, target):
            raise GraphQLError(
                str(_("You don't have permission to perform this action")),
                extensions={"code": "permission_required"},
            )

        comment = Comment(user=info.context.user, target=target, body=input.get("body"))

        if apps.is_installed("baseapp_profiles"):
            if input.get("profile_id") or info.context.user.current_profile:
                comment.profile = (
                    get_obj_from_relay_id(info, input.get("profile_id"))
                    if input.get("profile_id")
                    else info.context.user.current_profile
                )

                if not info.context.user.has_perm(
                    f"{app_label}.add_comment_with_profile", comment.profile
                ):
                    raise GraphQLError(
                        str(_("You don't have permission to perform this action")),
                        extensions={"code": "permission_required"},
                    )

        if input.get("in_reply_to_id"):
            comment.in_reply_to = get_obj_from_relay_id(info, input.get("in_reply_to_id"))

            if not info.context.user.has_perm(f"{app_label}.reply_comment", comment.in_reply_to):
                raise GraphQLError(
                    str(_("You don't have permission to perform this action")),
                    extensions={"code": "permission_required"},
                )

        _set_public_activity(info, activity_name, target)

        mentioned_profile_ids = input.pop("mentioned_profile_ids", None) or []
        form = cls.get_form_class()(instance=comment, data=input)
        if form.is_valid():
            form.save()

            if hasattr(comment, "profile") and comment.profile:
                comment.profile.refresh_from_db()
            if comment.in_reply_to:
                comment.in_reply_to.refresh_from_db()

            if mentioned_profile_ids:
                if service := shared_services.get("mentions"):
                    service.update_mentions(
                        comment,
                        mentioned_profile_ids,
                        exclude_profile=getattr(info.context.user, "current_profile", None),
                    )

            return cls(
                comment=CommentObjectType._meta.connection.Edge(node=comment),
            )
        else:
            errors = ErrorType.from_errors(form.errors)
            _set_errors_flag_to_context(info)

            return cls(errors=errors)


class CommentUpdate(RelayMutation):
    """Edit a comment. Extend it like `CommentCreate`, with `Meta.name = "CommentUpdatePayload"`."""

    comment = graphene.Field(CommentObjectType)

    class Input:
        id = graphene.ID(required=True)
        body = graphene.String(required=True)
        mentioned_profile_ids = graphene.List(graphene.ID, required=False)

    @classmethod
    def get_form_class(cls) -> type[forms.ModelForm]:
        """The form that validates and saves the comment's writable fields."""
        return CommentForm

    @classmethod
    @login_required
    def mutate_and_get_payload(cls, root, info, **input) -> "CommentUpdate":
        mentioned_profile_ids = input.pop("mentioned_profile_ids", None)
        pk = get_pk_from_relay_id(input.get("id"))
        comment = Comment.objects.get(pk=pk)
        activity_name = f"{app_label}.change_comment"

        if not info.context.user.has_perm(activity_name, comment):
            raise GraphQLError(
                str(_("You don't have permission to perform this action")),
                extensions={"code": "permission_required"},
            )

        _set_public_activity(info, activity_name, comment.target)

        comment.is_edited = True

        form = cls.get_form_class()(instance=comment, data=input)
        if form.is_valid():
            comment = form.save()

            if mentioned_profile_ids is not None:
                if service := shared_services.get("mentions"):
                    service.update_mentions(
                        comment,
                        mentioned_profile_ids,
                        exclude_profile=getattr(info.context.user, "current_profile", None),
                    )

            return cls(
                comment=comment,
            )
        else:
            errors = ErrorType.from_errors(form.errors)
            _set_errors_flag_to_context(info)

            return cls(errors=errors)


class CommentPin(RelayMutation):
    comment = graphene.Field(CommentObjectType)

    class Input:
        id = graphene.ID(required=True)

    @classmethod
    @login_required
    def mutate_and_get_payload(cls, root, info, **input) -> "CommentPin":
        pk = get_pk_from_relay_id(input.get("id"))
        comment = Comment.objects.get(pk=pk)
        activity_name = f"{app_label}.pin_comment"

        if not info.context.user.has_perm(activity_name, comment):
            raise GraphQLError(
                str(_("You don't have permission to perform this action")),
                extensions={"code": "permission_required"},
            )

        _set_public_activity(info, activity_name, comment.target)

        MAX_PINS_PER_THREAD = getattr(settings, "BASEAPP_COMMENTS_MAX_PINS_PER_THREAD", None)
        if MAX_PINS_PER_THREAD is not None:
            if comment.in_reply_to_id:
                qs = Comment.objects_visible.filter(in_reply_to_id=comment.in_reply_to_id)
            else:
                qs = Comment.objects_visible.filter(
                    target_document_id=comment.target_document_id,
                    in_reply_to__isnull=True,
                )

            if qs.filter(is_pinned=True).count() >= MAX_PINS_PER_THREAD:
                raise GraphQLError(
                    str(
                        _("You can't pin more than %(max_pins)s comments in this thread")
                        % {"max_pins": MAX_PINS_PER_THREAD}
                    ),
                    extensions={"code": "max_pins_reached"},
                )

        comment.is_pinned = not comment.is_pinned
        comment.save()

        return CommentPin(comment=comment)


class CommentDelete(RelayMutation):
    deleted_id = graphene.ID()
    target = graphene.Field(CommentsInterface)
    in_reply_to = graphene.Field(CommentObjectType)

    class Input:
        id = graphene.ID(required=True)

    @classmethod
    @login_required
    def mutate_and_get_payload(cls, root, info, **input) -> "CommentDelete":
        relay_id = input.get("id")
        pk = get_pk_from_relay_id(relay_id)
        obj = Comment.objects.get(pk=pk)

        error_exception = GraphQLError(
            str(_("You don't have permission to perform this action")),
            extensions={"code": "permission_required"},
        )
        if not obj:
            raise error_exception

        if not info.context.user.has_perm(f"{app_label}.delete_comment", obj):
            raise error_exception

        target = obj.target
        in_reply_to = obj.in_reply_to

        obj.delete()

        return CommentDelete(
            deleted_id=relay_id,
            target=viewable_comment(target, info),
            in_reply_to=viewable_comment(in_reply_to, info),
        )


class CommentsMutations(object):
    comment_create = CommentCreate.Field()
    comment_update = CommentUpdate.Field()
    comment_pin = CommentPin.Field()
    comment_delete = CommentDelete.Field()

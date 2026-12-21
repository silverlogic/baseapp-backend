import graphene
import swapper
from django.apps import apps
from django.db.models import Model
from django.utils.translation import gettext_lazy as _
from graphql.error import GraphQLError
from graphql_relay.connection.arrayconnection import offset_to_cursor

from baseapp_core.graphql import RelayMutation, get_obj_from_relay_id, login_required
from baseapp_core.models import DocumentId
from baseapp_core.plugins import shared_services

from ..services import IS_REACTIONS_ENABLED_ANNOTATION, REACTIONS_COUNT_ANNOTATION
from .object_types import ReactionsInterface, ReactionTypesEnum

Reaction = swapper.load_model("baseapp_reactions", "Reaction")
ReactionObjectType = Reaction.get_graphql_object_type()


def _refresh_target(target: Model) -> None:
    """Reload `target` so the payload shows the reaction counts after the toggle.

    The target came through get_node, whose queryset may annotate the reaction metadata from
    before the toggle. `refresh_from_db()` keeps annotations, so drop them and let the resolvers
    read the current values.
    """
    target.refresh_from_db()
    for annotation in (REACTIONS_COUNT_ANNOTATION, IS_REACTIONS_ENABLED_ANNOTATION):
        vars(target).pop(annotation, None)


class ReactionToggle(RelayMutation):
    reaction = graphene.Field(ReactionObjectType._meta.connection.Edge, required=False)
    target = graphene.Field(ReactionsInterface)
    reaction_deleted_id = graphene.ID(required=False)

    class Input:
        target_object_id = graphene.ID(required=True)
        reaction_type = graphene.Field(ReactionTypesEnum, required=True)
        if apps.is_installed("baseapp_profiles"):
            profile_object_id = graphene.ID(required=False)

    @classmethod
    @login_required
    def mutate_and_get_payload(cls, root, info, **input) -> "ReactionToggle":
        # Through get_node, so a target the user can't see (node(id) returns null) can't be
        # reacted to, nor read back from the payload.
        target = get_obj_from_relay_id(info, input.get("target_object_id"), get_node=True)
        reaction_type = input["reaction_type"]
        activity_name = "baseapp_reactions.add_reaction"

        if target is None or not info.context.user.has_perm(activity_name, target):
            raise GraphQLError(
                str(_("You don't have permission to perform this action")),
                extensions={"code": "permission_required"},
            )

        target_document = DocumentId.get_or_create_for_object(target)

        if service := shared_services.get("activity_log"):
            service.set_public_activity(verb=activity_name)

        if apps.is_installed("baseapp_profiles"):
            profile = info.context.user.current_profile
            if input.get("profile_object_id"):
                profile = get_obj_from_relay_id(info, input.get("profile_object_id"))

            if not info.context.user.has_perm(
                "baseapp_reactions.add_reaction_with_profile", profile
            ):
                raise GraphQLError(
                    str(_("You don't have permission to perform this action")),
                    extensions={"code": "permission_required"},
                )

            reaction, created = Reaction.objects.get_or_create(
                profile=profile,
                target_document=target_document,
                defaults={"reaction_type": reaction_type, "user": info.context.user},
            )
        else:
            reaction, created = Reaction.objects.get_or_create(
                user=info.context.user,
                target_document=target_document,
                defaults={"reaction_type": reaction_type},
            )
        if not created:
            if reaction.reaction_type == reaction_type:
                if not info.context.user.has_perm("baseapp_reactions.delete_reaction", reaction):
                    raise GraphQLError(
                        str(_("You don't have permission to perform this action")),
                        extensions={"code": "permission_required"},
                    )

                reaction_deleted_id = reaction.relay_id
                reaction.delete()
                _refresh_target(target)
                return ReactionToggle(target=target, reaction_deleted_id=reaction_deleted_id)

            if not info.context.user.has_perm("baseapp_reactions.change_reaction", reaction):
                raise GraphQLError(
                    str(_("You don't have permission to perform this action")),
                    extensions={"code": "permission_required"},
                )

            reaction.reaction_type = reaction_type
            reaction.save()

        _refresh_target(target)

        return ReactionToggle(
            reaction=ReactionObjectType._meta.connection.Edge(
                node=reaction, cursor=offset_to_cursor(0)
            ),
            target=target,
        )


class ReactionsMutations(object):
    reaction_toggle = ReactionToggle.Field()

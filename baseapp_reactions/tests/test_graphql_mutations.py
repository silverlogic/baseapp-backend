from unittest.mock import patch

import pytest
import swapper
from django.db.models import Model
from django.test import override_settings

from baseapp_comments.tests.factories import CommentFactory
from baseapp_core.graphql.testing.fixtures import GraphQLClient, graphql_query
from baseapp_core.plugins import shared_services
from baseapp_core.tests.factories import UserFactory
from baseapp_profiles.tests.factories import ProfileFactory
from baseapp_reactions.tests.factories import ReactionFactory

Reaction = swapper.load_model("baseapp_reactions", "Reaction")
ReactionTypes = Reaction.ReactionTypes

pytestmark = pytest.mark.django_db


def _reactions_count(obj) -> dict:
    """Read the per-type reactions count for `obj` via the metadata service.
    Replaces direct attribute access on the legacy `ReactableModel` mixin column."""
    return shared_services.get("reactable_metadata").get_reactions_count(obj)


REACTION_TOGGLE_GRAPHQL = """
    mutation ReactionToggleMutation($input: ReactionToggleInput!) {
        reactionToggle(input: $input) {
            reaction {
                node {
                    id
                    reactionType
                }
            }
        }
    }
"""


def test_anon_cant_react(graphql_client) -> None:
    comment = CommentFactory()

    response = graphql_client(
        REACTION_TOGGLE_GRAPHQL,
        variables={"input": {"targetObjectId": comment.relay_id, "reactionType": "LIKE"}},
    )
    content = response.json()
    assert content["errors"][0]["message"] == "authentication required"
    assert Reaction.objects.count() == 0


def test_user_can_add_reaction(graphql_user_client) -> None:
    comment = CommentFactory()

    with override_settings(BASEAPP_REACTIONS_ENABLE_NOTIFICATIONS=True):
        with patch(
            "baseapp_reactions.notifications.send_reaction_created_notification.delay"
        ) as mock:
            # create reaction with type LIKE
            graphql_user_client(
                REACTION_TOGGLE_GRAPHQL,
                variables={
                    "input": {
                        "targetObjectId": comment.relay_id,
                        "reactionType": ReactionTypes.LIKE.name,
                    }
                },
            )
            assert mock.called
            assert Reaction.objects.count() == 1


def test_more_than_one_user_can_add_reaction(graphql_user_client, django_client) -> None:
    comment = CommentFactory()

    # create reaction with type LIKE
    # user 1 likes the comment
    graphql_user_client(
        REACTION_TOGGLE_GRAPHQL,
        variables={
            "input": {
                "targetObjectId": comment.relay_id,
                "reactionType": ReactionTypes.LIKE.name,
            }
        },
    )

    comment.refresh_from_db()
    reactions = Reaction.objects.all()
    assert reactions.count() == 1
    assert _reactions_count(comment)["total"] == 1
    assert _reactions_count(comment)["LIKE"] == 1
    assert _reactions_count(comment)["DISLIKE"] == 0

    # user 2 likes the comment
    user_2 = UserFactory()
    django_client.force_login(user_2)
    graphql_query(
        REACTION_TOGGLE_GRAPHQL,
        variables={
            "input": {
                "targetObjectId": comment.relay_id,
                "reactionType": ReactionTypes.LIKE.name,
            }
        },
        client=django_client,
    )
    comment.refresh_from_db()
    reactions = Reaction.objects.all()
    assert reactions.count() == 2
    assert _reactions_count(comment)["total"] == 2
    assert _reactions_count(comment)["LIKE"] == 2
    assert _reactions_count(comment)["DISLIKE"] == 0


def test_user_can_change_reaction(django_user_client, graphql_user_client) -> None:
    comment = CommentFactory()
    reaction = ReactionFactory(
        target=comment,
        user=django_user_client.user,
        profile=django_user_client.user.profile,
        reaction_type=ReactionTypes.LIKE,
    )
    # change reaction with type LIKE to DISLIKE
    graphql_user_client(
        REACTION_TOGGLE_GRAPHQL,
        variables={
            "input": {
                "targetObjectId": comment.relay_id,
                "reactionType": ReactionTypes.DISLIKE.name,
            }
        },
    )
    comment.refresh_from_db()
    reaction.refresh_from_db()
    assert reaction.reaction_type == ReactionTypes.DISLIKE
    assert _reactions_count(comment)["total"] == 1
    assert _reactions_count(comment)["LIKE"] == 0
    assert _reactions_count(comment)["DISLIKE"] == 1


def test_user_can_remove_reaction(django_user_client, graphql_user_client) -> None:
    comment = CommentFactory()

    ReactionFactory(
        target=comment,
        user=django_user_client.user,
        profile=django_user_client.user.profile,
        reaction_type=ReactionTypes.DISLIKE,
    )
    # remove reaction
    graphql_user_client(
        REACTION_TOGGLE_GRAPHQL,
        variables={
            "input": {
                "targetObjectId": comment.relay_id,
                "reactionType": ReactionTypes.DISLIKE.name,
            }
        },
    )
    assert Reaction.objects.count() == 0
    comment.refresh_from_db()
    assert _reactions_count(comment)["total"] == 0
    assert _reactions_count(comment)["LIKE"] == 0
    assert _reactions_count(comment)["DISLIKE"] == 0


def test_user_can_react_with_profile(django_user_client, graphql_user_client) -> None:
    profile = ProfileFactory(owner=django_user_client.user)
    target = CommentFactory()

    with override_settings(BASEAPP_REACTIONS_ENABLE_NOTIFICATIONS=True):
        with patch(
            "baseapp_reactions.notifications.send_reaction_created_notification.delay"
        ) as mock:
            graphql_user_client(
                REACTION_TOGGLE_GRAPHQL,
                variables={
                    "input": {
                        "targetObjectId": target.relay_id,
                        "reactionType": ReactionTypes.DISLIKE.name,
                        "profileObjectId": profile.relay_id,
                    }
                },
            )
            assert mock.called
    assert Reaction.objects.count() == 1


def test_user_cant_react_with_profile(graphql_user_client) -> None:
    profile = ProfileFactory()
    target = CommentFactory()

    response = graphql_user_client(
        REACTION_TOGGLE_GRAPHQL,
        variables={
            "input": {
                "targetObjectId": target.relay_id,
                "reactionType": ReactionTypes.DISLIKE.name,
                "profileObjectId": profile.relay_id,
            }
        },
    )
    content = response.json()
    assert content["errors"][0]["extensions"]["code"] == "permission_required"
    assert Reaction.objects.all().count() == 0


REACTION_TOGGLE_TARGET_COUNT_GRAPHQL = """
    mutation ReactionToggleMutation($input: ReactionToggleInput!) {
        reactionToggle(input: $input) {
            target {
                ... on Comment {
                    reactionsCount {
                        total
                        LIKE
                        DISLIKE
                    }
                }
            }
        }
    }
"""


def _toggle_payload_count(
    graphql_user_client: GraphQLClient, comment: Model, reaction_type: str
) -> dict:
    response = graphql_user_client(
        REACTION_TOGGLE_TARGET_COUNT_GRAPHQL,
        variables={"input": {"targetObjectId": comment.relay_id, "reactionType": reaction_type}},
    )
    content = response.json()
    assert "errors" not in content, content
    return content["data"]["reactionToggle"]["target"]["reactionsCount"]


def test_reaction_toggle_payload_counts_the_added_reaction(
    graphql_user_client: GraphQLClient,
) -> None:
    # The target is loaded through get_node, whose queryset annotates the reactions count from
    # before the toggle; the payload must show the count after it.
    comment = CommentFactory()

    count = _toggle_payload_count(graphql_user_client, comment, ReactionTypes.LIKE.name)

    assert count == {"total": 1, "LIKE": 1, "DISLIKE": 0}


def test_reaction_toggle_payload_counts_the_removed_reaction(
    graphql_user_client: GraphQLClient,
) -> None:
    comment = CommentFactory()
    _toggle_payload_count(graphql_user_client, comment, ReactionTypes.LIKE.name)

    count = _toggle_payload_count(graphql_user_client, comment, ReactionTypes.LIKE.name)

    assert count == {"total": 0, "LIKE": 0, "DISLIKE": 0}


def test_reaction_toggle_payload_counts_the_changed_reaction(
    graphql_user_client: GraphQLClient,
) -> None:
    comment = CommentFactory()
    _toggle_payload_count(graphql_user_client, comment, ReactionTypes.LIKE.name)

    count = _toggle_payload_count(graphql_user_client, comment, ReactionTypes.DISLIKE.name)

    assert count == {"total": 1, "LIKE": 0, "DISLIKE": 1}

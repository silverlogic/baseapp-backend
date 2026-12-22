from typing import TYPE_CHECKING

import pytest
import swapper

from baseapp.content_feed.tests.factories import ContentPostFactory
from baseapp_blocks.tests.factories import BlockFactory
from baseapp_chats.tests.factories import ChatRoomFactory, ChatRoomParticipantFactory
from baseapp_core.models import DocumentId
from baseapp_core.testing import assert_queries_dont_grow
from baseapp_core.tests.factories import UserFactory
from baseapp_profiles.tests.factories import ProfileFactory

if TYPE_CHECKING:
    from django.db.models import Model

Report = swapper.load_model("baseapp_reports", "Report")
ReportType = swapper.load_model("baseapp_reports", "ReportType")

pytestmark = pytest.mark.django_db

REPORT_CREATE_GRAPHQL = """
mutation ReportCreate($input: ReportCreateInput!) {
    reportCreate(input: $input) {
        report {
            node {
                id
            }
        }
        target {
            ... on Node {
                id
            }
            reportsCount
            myReport {
                id
            }
        }
    }
}
"""

REPORT_TYPES_GRAPHQL = """
query ReportTypes($targetObjectId: String) {
    allReportTypes(topLevelOnly: true, targetObjectId: $targetObjectId) {
        edges {
            node {
                key
                subTypes {
                    edges {
                        node {
                            key
                        }
                    }
                }
            }
        }
    }
}
"""

CAN_REPORT_GRAPHQL = """
query CanReport($id: ID!) {
    node(id: $id) {
        ... on PermissionsInterface {
            canReport: hasPerm(perm: "report")
        }
        ... on ReportsInterface {
            reportsCount
            myReport {
                id
            }
        }
    }
}
"""

CHAT_ROOM_REPORT_TYPES = {"spam", "inappropriate", "scam", "violence", "bulling", "other"}
CONTENT_POST_REPORT_TYPES = {
    "spam",
    "inappropriate",
    "fake",
    "scam",
    "adult_content",
    "violence",
    "bulling",
    "other",
}


def _report_variables(target, report_type) -> dict:
    return {
        "input": {
            "targetObjectId": target.relay_id,
            "reportTypeId": report_type.relay_id,
            "reportSubject": "details",
        }
    }


def _room_with(*profiles: "Model", is_group: bool) -> "Model":
    room = ChatRoomFactory(is_group=is_group, title="The group" if is_group else None)
    for profile in profiles:
        ChatRoomParticipantFactory(room=room, profile=profile)
    return room


def _report_type_keys(graphql_user_client, target) -> set[str]:
    response = graphql_user_client(
        REPORT_TYPES_GRAPHQL, variables={"targetObjectId": target.relay_id}
    )
    edges = response.json()["data"]["allReportTypes"]["edges"]
    return {edge["node"]["key"] for edge in edges}


# Chat rooms


@pytest.mark.parametrize("is_group", [True, False])
def test_participant_can_report_chat_room(
    django_user_client, graphql_user_client, is_group
) -> None:
    room = _room_with(django_user_client.user.profile, ProfileFactory(), is_group=is_group)
    report_type = ReportType.objects.get(key="spam")

    response = graphql_user_client(
        REPORT_CREATE_GRAPHQL, variables=_report_variables(room, report_type)
    )
    content = response.json()

    assert "errors" not in content
    payload = content["data"]["reportCreate"]
    assert payload["target"]["id"] == room.relay_id
    assert payload["target"]["reportsCount"]["total"] == 1
    assert payload["target"]["reportsCount"]["spam"] == 1
    assert payload["target"]["myReport"]["id"] == payload["report"]["node"]["id"]
    assert Report.objects.get().target == room


def test_non_participant_cant_report_chat_room(graphql_user_client) -> None:
    room = _room_with(ProfileFactory(), ProfileFactory(), is_group=True)
    report_type = ReportType.objects.get(key="spam")

    response = graphql_user_client(
        REPORT_CREATE_GRAPHQL, variables=_report_variables(room, report_type)
    )
    content = response.json()

    assert content["errors"][0]["extensions"]["code"] == "permission_required"
    assert Report.objects.count() == 0


def test_former_participant_cant_report_chat_room(django_user_client, graphql_user_client) -> None:
    room = _room_with(ProfileFactory(), ProfileFactory(), is_group=True)
    participant = ChatRoomParticipantFactory(room=room, profile=django_user_client.user.profile)
    participant.delete()
    report_type = ReportType.objects.get(key="spam")

    response = graphql_user_client(
        REPORT_CREATE_GRAPHQL, variables=_report_variables(room, report_type)
    )

    assert response.json()["errors"][0]["extensions"]["code"] == "permission_required"
    assert Report.objects.count() == 0


def test_cant_report_chat_room_with_blocked_participant(
    django_user_client, graphql_user_client
) -> None:
    other = ProfileFactory()
    room = _room_with(django_user_client.user.profile, other, is_group=False)
    BlockFactory(actor=django_user_client.user.profile, target=other)
    report_type = ReportType.objects.get(key="spam")

    response = graphql_user_client(
        REPORT_CREATE_GRAPHQL, variables=_report_variables(room, report_type)
    )

    assert response.json()["errors"][0]["extensions"]["code"] == "permission_required"
    assert Report.objects.count() == 0


def test_anon_cant_report_chat_room(graphql_client) -> None:
    room = _room_with(ProfileFactory(), ProfileFactory(), is_group=True)
    report_type = ReportType.objects.get(key="spam")

    response = graphql_client(REPORT_CREATE_GRAPHQL, variables=_report_variables(room, report_type))

    assert response.json()["errors"][0]["message"] == "authentication required"
    assert Report.objects.count() == 0


def test_seeded_report_types_are_scoped_to_chat_rooms(
    django_user_client, graphql_user_client
) -> None:
    room = _room_with(django_user_client.user.profile, ProfileFactory(), is_group=True)

    assert _report_type_keys(graphql_user_client, room) == CHAT_ROOM_REPORT_TYPES


@pytest.mark.parametrize("is_group", [True, False])
def test_participant_can_report_chat_room_permission(
    django_user_client, graphql_user_client, is_group
) -> None:
    room = _room_with(django_user_client.user.profile, ProfileFactory(), is_group=is_group)

    response = graphql_user_client(CAN_REPORT_GRAPHQL, variables={"id": room.relay_id})
    node = response.json()["data"]["node"]

    assert node["canReport"] is True
    assert node["reportsCount"]["total"] == 0
    assert node["myReport"] is None


def test_chat_room_str_shows_title_or_participants() -> None:
    alice = ProfileFactory(name="Alice")
    bob = ProfileFactory(name="Bob")

    assert str(_room_with(alice, bob, is_group=True)) == "The group"
    assert str(_room_with(alice, bob, is_group=False)) == "Direct: Alice, Bob"


# Content posts


def test_user_can_report_someone_elses_post(django_user_client, graphql_user_client) -> None:
    post = ContentPostFactory(user=UserFactory())
    report_type = ReportType.objects.get(key="fake")

    response = graphql_user_client(
        REPORT_CREATE_GRAPHQL, variables=_report_variables(post, report_type)
    )
    content = response.json()

    assert "errors" not in content
    payload = content["data"]["reportCreate"]
    assert payload["target"]["id"] == post.relay_id
    assert payload["target"]["reportsCount"]["total"] == 1
    assert payload["target"]["myReport"]["id"] == payload["report"]["node"]["id"]
    assert Report.objects.get().target == post


def test_user_cant_report_own_post(django_user_client, graphql_user_client) -> None:
    post = ContentPostFactory(user=django_user_client.user)
    report_type = ReportType.objects.get(key="fake")

    response = graphql_user_client(
        REPORT_CREATE_GRAPHQL, variables=_report_variables(post, report_type)
    )
    content = response.json()

    assert content["errors"][0]["message"] == "You cannot report yourself"
    assert Report.objects.count() == 0


def test_seeded_report_types_are_scoped_to_posts(graphql_user_client) -> None:
    post = ContentPostFactory(user=UserFactory())

    assert _report_type_keys(graphql_user_client, post) == CONTENT_POST_REPORT_TYPES


def test_can_report_post_permission(django_user_client, graphql_user_client) -> None:
    others_post = ContentPostFactory(user=UserFactory())
    own_post = ContentPostFactory(user=django_user_client.user)
    profile = ProfileFactory(owner=django_user_client.user)
    profile_post = ContentPostFactory(user=UserFactory(), profile=profile)

    def can_report(post, **kwargs) -> bool:
        response = graphql_user_client(
            CAN_REPORT_GRAPHQL, variables={"id": post.relay_id}, **kwargs
        )
        return response.json()["data"]["node"]["canReport"]

    assert can_report(others_post) is True
    assert can_report(own_post) is False
    assert can_report(profile_post, headers={"HTTP_CURRENT_PROFILE": profile.relay_id}) is False


def test_anon_cant_report_post_permission(graphql_client) -> None:
    post = ContentPostFactory(user=UserFactory())

    response = graphql_client(CAN_REPORT_GRAPHQL, variables={"id": post.relay_id})

    assert response.json()["data"]["node"]["canReport"] is False


def test_content_post_str_shows_author_and_content() -> None:
    profile = ProfileFactory(name="Alice")
    post = ContentPostFactory(user=UserFactory(), profile=profile, content="x" * 80)

    assert str(post) == f"Alice: {'x' * 49}…"


# List paths: reportsCount / myReport must not cost a query per row.

CHAT_ROOMS_REPORTS_LISTING = """
query UserChatRoomsReports {
    me {
        profile {
            chatRooms {
                edges {
                    node {
                        id
                        reportsCount
                        myReport {
                            id
                        }
                    }
                }
            }
        }
    }
}
"""

CONTENT_POSTS_REPORTS_LISTING = """
query ContentPostsReports {
    contentPosts {
        edges {
            node {
                id
                reportsCount
                myReport {
                    id
                }
            }
        }
    }
}
"""


def _reported_room(profile, reporter) -> None:
    room = _room_with(profile, ProfileFactory(), is_group=True)
    Report.objects.create(
        user=reporter,
        target_document=DocumentId.get_or_create_for_object(room),
        report_type=ReportType.objects.get(key="spam"),
    )


def _reported_post(reporter) -> None:
    post = ContentPostFactory(user=UserFactory())
    Report.objects.create(
        user=reporter,
        target_document=DocumentId.get_or_create_for_object(post),
        report_type=ReportType.objects.get(key="spam"),
    )


def test_chat_rooms_listing_reports_fields_dont_n_plus_one(
    django_user_client, graphql_user_client
) -> None:
    user = django_user_client.user

    assert_queries_dont_grow(
        run=lambda: graphql_user_client(CHAT_ROOMS_REPORTS_LISTING),
        add_items=lambda n: [_reported_room(user.profile, user) for _ in range(n)],
        small=1,
        big=5,
        hint="ChatRoomObjectType.pre_optimization_hook lost its reportable_metadata annotations",
    )


def test_content_posts_listing_reports_fields_dont_n_plus_one(
    django_user_client, graphql_user_client
) -> None:
    user = django_user_client.user

    assert_queries_dont_grow(
        run=lambda: graphql_user_client(CONTENT_POSTS_REPORTS_LISTING),
        add_items=lambda n: [_reported_post(user) for _ in range(n)],
        small=1,
        big=5,
        # `contentPosts` is a `DjangoFilterConnectionField`, so the optimizer doesn't run and
        # each post's relay `id` costs a query already (pre-existing). The reports fields
        # must not add to that.
        per_item=1,
        hint="ContentPostObjectType.get_queryset lost its reportable_metadata annotations",
    )

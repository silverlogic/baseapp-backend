from datetime import timedelta

import pytest
import swapper
from django.utils import timezone
from freezegun import freeze_time

from baseapp_blocks.tests.factories import BlockFactory
from baseapp_chats.models import AbstractBaseChatRoom
from baseapp_core.graphql.testing.fixtures import graphql_query
from baseapp_core.tests.factories import UserFactory
from baseapp_profiles.tests.factories import ProfileFactory

from .factories import ChatRoomFactory, ChatRoomParticipantFactory, MessageFactory

pytestmark = pytest.mark.django_db

ChatRoomParticipant = swapper.load_model("baseapp_chats", "ChatRoomParticipant")
UnreadMessageCount = swapper.load_model("baseapp_chats", "UnreadMessageCount")


USER_ROOMS_GRAPHQL = """
    query UserRooms {
        me {
            profile {
                chatRooms {
                    edges {
                        node {
                            id
                        }
                    }
                }
            }
        }
    }
"""

ROOM_GRAPHQL = """
    query GetRoom($roomId: ID!) {
        chatRoom(id: $roomId) {
            allMessages {
                edges {
                    node {
                        id
                        content
                        messageType
                    }
                }
            }
        }
    }
"""

PROFILE_ROOMS_GRAPHQL = """
    query ProfileRooms($profileId: ID!, $archived: Boolean, $unreadMessages: Boolean, $q: String) {
        profile(id: $profileId) {
            id
            name
            ... on ChatRoomsInterface {
                chatRooms (archived: $archived, unreadMessages: $unreadMessages, q: $q) {
                    edges {
                        node {
                            id
                            unreadMessages(profileId: $profileId) {
                                count
                                markedUnread
                            }
                        }
                    }
                }
            }
        }
    }
"""

ROOM_PARTICIPANTS_GRAPHQL = """
    query GetRoomParticipants($roomId: ID!, $q: String) {
        chatRoom(id: $roomId) {
            id
            participants(q: $q) {
                edges {
                    node {
                        id
                        profile {
                            id
                            name
                        }
                    }
                }
            }
        }
    }
"""

ROOM_TITLE_GRAPHQL = """
        query GetRoom($roomId: ID!) {
            chatRoom(id: $roomId) {
                id
                title
            }
        }
    """

ROOM_TITLE_AND_IMAGE_GRAPHQL = """
        query GetRoom($roomId: ID!) {
            chatRoom(id: $roomId) {
                id
                image(width: 100, height: 100)
            }
        }
    """

ROOM_OTHER_PARTICIPANT_GRAPHQL = """
        query GetRoom($roomId: ID!) {
            chatRoom(id: $roomId) {
                id
                isGroup
                otherParticipant {
                    id
                    profile {
                        name
                    }
                }
            }
        }
    """

ROOM_IS_SOLE_ADMIN_GRAPHQL = """
        query GetRoom($roomId: ID!) {
            chatRoom(id: $roomId) {
                id
                isSoleAdmin
            }
        }
    """


def test_user_can_list_rooms(graphql_user_client, django_user_client) -> None:
    user_profie = ProfileFactory()
    friend_profile = ProfileFactory()

    user_room = ChatRoomFactory(created_by=user_profie.owner)
    friend_room = ChatRoomFactory(created_by=friend_profile.owner)

    ChatRoomParticipantFactory(profile=user_profie, room=user_room)
    ChatRoomParticipantFactory(profile=friend_profile, room=friend_room)

    ChatRoomParticipantFactory(profile=django_user_client.user.profile, room=user_room)
    ChatRoomParticipantFactory(profile=django_user_client.user.profile, room=friend_room)

    # Add messages so the rooms are visible to the recipient
    MessageFactory(room=user_room, profile=user_profie)
    MessageFactory(room=friend_room, profile=friend_profile)

    response = graphql_user_client(
        USER_ROOMS_GRAPHQL,
        variables={},
    )

    content = response.json()

    assert len(content["data"]["me"]["profile"]["chatRooms"]["edges"]) == 2


def test_unread_messages_count(graphql_user_client, django_user_client) -> None:
    my_profile = django_user_client.user.profile
    friend_profile = ProfileFactory()
    room = ChatRoomFactory(created_by=django_user_client.user)

    ChatRoomParticipantFactory(room=room, profile=my_profile)
    ChatRoomParticipantFactory(room=room, profile=friend_profile)

    MessageFactory(room=room, profile=friend_profile)

    response = graphql_user_client(
        PROFILE_ROOMS_GRAPHQL,
        variables={"profileId": my_profile.relay_id},
    )

    content = response.json()

    assert len(content["data"]["profile"]["chatRooms"]["edges"]) == 1
    assert (
        content["data"]["profile"]["chatRooms"]["edges"][0]["node"]["unreadMessages"]["count"] == 1
    )


def test_filter_rooms_with_unread_messages(graphql_user_client, django_user_client) -> None:
    my_profile = django_user_client.user.profile
    friend_in_room_with_unread = ProfileFactory()
    friend_in_room_with_read = ProfileFactory()
    room_with_unread = ChatRoomFactory(created_by=django_user_client.user)
    room_with_read = ChatRoomFactory(created_by=django_user_client.user)

    ChatRoomParticipantFactory(room=room_with_unread, profile=my_profile)
    ChatRoomParticipantFactory(room=room_with_unread, profile=friend_in_room_with_unread)

    MessageFactory(room=room_with_unread, profile=friend_in_room_with_unread)

    ChatRoomParticipantFactory(room=room_with_read, profile=my_profile)
    ChatRoomParticipantFactory(room=room_with_read, profile=friend_in_room_with_read)

    read_message = MessageFactory(room=room_with_read, profile=friend_in_room_with_read)

    read_message.statuses.filter(profile=my_profile).update(is_read=True)

    response = graphql_user_client(
        PROFILE_ROOMS_GRAPHQL,
        variables={"profileId": my_profile.relay_id, "unreadMessages": True},
    )

    content = response.json()

    assert len(content["data"]["profile"]["chatRooms"]["edges"]) == 1
    assert (
        content["data"]["profile"]["chatRooms"]["edges"][0]["node"]["id"]
        == room_with_unread.relay_id
    )


def test_archived_chats(django_client) -> None:
    me = UserFactory()
    my_profile = me.profile
    friend = UserFactory()
    friend_profile = friend.profile
    room = ChatRoomFactory(created_by=me)

    ChatRoomParticipantFactory(room=room, profile=my_profile, has_archived_room=True)
    ChatRoomParticipantFactory(room=room, profile=friend_profile)

    django_client.force_login(me)
    response = graphql_query(
        PROFILE_ROOMS_GRAPHQL,
        variables={"profileId": my_profile.relay_id, "archived": True},
        client=django_client,
    )

    content = response.json()

    assert len(content["data"]["profile"]["chatRooms"]["edges"]) == 1

    django_client.force_login(friend)
    response = graphql_query(
        PROFILE_ROOMS_GRAPHQL,
        variables={"profileId": friend_profile.relay_id, "archived": True},
        client=django_client,
    )

    content = response.json()

    assert len(content["data"]["profile"]["chatRooms"]["edges"]) == 0


def test_can_filter_by_room_title(django_client) -> None:
    user_1 = UserFactory(first_name="Luke", last_name="Skywalker")
    profile_1 = user_1.profile

    user_2 = UserFactory(first_name="Darth", last_name="Vader")
    profile_2 = user_2.profile

    profile_3 = ProfileFactory(name="Tester123")
    profile_4 = ProfileFactory(name="Luke Littler")

    room_1 = ChatRoomFactory(created_by=profile_1.owner, is_group=False)
    room_2 = ChatRoomFactory(created_by=profile_1.owner, is_group=False)
    room_3 = ChatRoomFactory(created_by=profile_1.owner, title="Lucky Luke", is_group=True)
    room_4 = ChatRoomFactory(created_by=profile_2.owner, title="Star Wars", is_group=True)

    ChatRoomParticipantFactory(room=room_1, profile=profile_1)
    ChatRoomParticipantFactory(room=room_1, profile=profile_2, has_archived_room=True)

    ChatRoomParticipantFactory(room=room_2, profile=profile_1, has_archived_room=True)
    ChatRoomParticipantFactory(room=room_2, profile=profile_4)

    ChatRoomParticipantFactory(room=room_3, profile=profile_1)
    ChatRoomParticipantFactory(room=room_3, profile=profile_2)
    ChatRoomParticipantFactory(room=room_3, profile=profile_3, has_archived_room=True)

    ChatRoomParticipantFactory(room=room_4, profile=profile_1, has_archived_room=True)
    ChatRoomParticipantFactory(room=room_4, profile=profile_2)

    # Add messages to 1-on-1 chats so they're visible to participants
    MessageFactory(room=room_1, profile=profile_1)
    MessageFactory(room=room_2, profile=profile_1)

    django_client.force_login(user_1)
    response = graphql_query(
        PROFILE_ROOMS_GRAPHQL,
        variables={"profileId": profile_1.relay_id, "q": "lUKE"},
        client=django_client,
    )
    content = response.json()

    rooms = content["data"]["profile"]["chatRooms"]["edges"]
    assert len(rooms) == 2
    room_ids = [room["node"]["id"] for room in rooms]
    assert room_1.relay_id not in room_ids  # room name 'Darth Vader'
    assert room_2.relay_id in room_ids  # room name 'Luke Littler'
    assert room_3.relay_id in room_ids  # room name 'Lucky Luke'
    assert room_4.relay_id not in room_ids  # room name 'Star Wars'

    django_client.force_login(user_2)
    response = graphql_query(
        PROFILE_ROOMS_GRAPHQL,
        variables={"profileId": profile_2.relay_id, "q": "u"},
        client=django_client,
    )
    content = response.json()

    rooms = content["data"]["profile"]["chatRooms"]["edges"]
    assert len(rooms) == 2
    room_ids = [room["node"]["id"] for room in rooms]
    assert room_1.relay_id in room_ids  # room name 'Luke Skywalker'
    assert room_2.relay_id not in room_ids  # not a member
    assert room_3.relay_id in room_ids  # room name 'Lucky Luke'
    assert room_4.relay_id not in room_ids  # room name 'Star Wars'


def test_can_filter_unread_rooms_by_title(django_client) -> None:
    user_1 = UserFactory(first_name="Luke", last_name="Skywalker (Artist)")
    profile_1 = user_1.profile
    profile_2 = ProfileFactory(name="Darth Vader")
    profile_3 = ProfileFactory(name="Han Solo")
    profile_4 = ProfileFactory(name="R2D2")

    room_1 = ChatRoomFactory(created_by=profile_2.owner, is_group=False)
    room_2 = ChatRoomFactory(created_by=profile_3.owner, is_group=False)
    room_3 = ChatRoomFactory(created_by=profile_4.owner, title="art exhibition", is_group=True)
    room_4 = ChatRoomFactory(created_by=profile_1.owner, title="Some group", is_group=True)
    room_5 = ChatRoomFactory(created_by=profile_1.owner, title="Star Wars, Part I", is_group=True)

    ChatRoomParticipantFactory(room=room_1, profile=profile_1, has_archived_room=True)
    ChatRoomParticipantFactory(room=room_1, profile=profile_2)

    ChatRoomParticipantFactory(room=room_2, profile=profile_1)
    ChatRoomParticipantFactory(room=room_2, profile=profile_4, has_archived_room=True)

    ChatRoomParticipantFactory(room=room_3, profile=profile_1)
    ChatRoomParticipantFactory(room=room_3, profile=profile_2, has_archived_room=True)
    ChatRoomParticipantFactory(room=room_3, profile=profile_3)

    ChatRoomParticipantFactory(room=room_4, profile=profile_1, has_archived_room=True)
    ChatRoomParticipantFactory(room=room_4, profile=profile_2)

    ChatRoomParticipantFactory(room=room_5, profile=profile_1)
    ChatRoomParticipantFactory(room=room_5, profile=profile_4)

    # Add message to room_1 so it's visible to profile_1 (who didn't create it)
    MessageFactory(room=room_1, profile=profile_2)
    # Mark room_1 as unread for profile_1
    unread_count, _ = UnreadMessageCount.objects.get_or_create(
        room=room_1, profile=profile_1, defaults={"count": 0}
    )
    unread_count.marked_unread = True
    unread_count.save()
    MessageFactory(room=room_2, profile=profile_4)
    MessageFactory(room=room_3, profile=profile_3)
    MessageFactory(room=room_4, profile=profile_2)
    MessageFactory(room=room_5, profile=profile_1)

    django_client.force_login(user_1)
    response = graphql_query(
        PROFILE_ROOMS_GRAPHQL,
        variables={"profileId": profile_1.relay_id, "unreadMessages": True, "q": "art"},
        client=django_client,
    )
    content = response.json()

    rooms = content["data"]["profile"]["chatRooms"]["edges"]
    assert len(rooms) == 2
    room_ids = [room["node"]["id"] for room in rooms]
    assert room_1.relay_id in room_ids  # room name 'Darth Vader'
    assert room_2.relay_id not in room_ids  # room name 'R2D2'
    assert room_3.relay_id in room_ids  # room name 'art exhibition'
    assert room_4.relay_id not in room_ids  # room name 'Some group'
    assert room_5.relay_id not in room_ids  # room name 'Star Wars, Part I', but no unread messages


def test_can_filter_archived_rooms_by_title(django_client) -> None:
    user_1 = UserFactory(first_name="Tester", last_name="11")
    profile_1 = user_1.profile
    profile_2 = ProfileFactory(name="Shrek")
    profile_3 = ProfileFactory(name="111111")
    profile_4 = ProfileFactory(name="112358")

    room_1 = ChatRoomFactory(created_by=profile_4.owner, title="11th street", is_group=True)
    room_2 = ChatRoomFactory(created_by=profile_4.owner, is_group=False)
    room_3 = ChatRoomFactory(created_by=profile_4.owner, title="10000 BC", is_group=True)
    room_4 = ChatRoomFactory(created_by=profile_4.owner, is_group=False)
    room_5 = ChatRoomFactory(created_by=profile_4.owner, title="Oceans 11", is_group=True)

    ChatRoomParticipantFactory(room=room_1, profile=profile_1)
    ChatRoomParticipantFactory(room=room_1, profile=profile_2, has_archived_room=True)
    ChatRoomParticipantFactory(room=room_1, profile=profile_4, has_archived_room=True)

    ChatRoomParticipantFactory(room=room_2, profile=profile_1, has_archived_room=True)
    ChatRoomParticipantFactory(room=room_2, profile=profile_2, has_archived_room=True)

    ChatRoomParticipantFactory(room=room_3, profile=profile_1, has_archived_room=True)
    ChatRoomParticipantFactory(room=room_3, profile=profile_2, has_archived_room=True)
    ChatRoomParticipantFactory(room=room_3, profile=profile_3, has_archived_room=True)

    ChatRoomParticipantFactory(room=room_4, profile=profile_1, has_archived_room=True)
    ChatRoomParticipantFactory(room=room_4, profile=profile_3)

    ChatRoomParticipantFactory(room=room_5, profile=profile_1, has_archived_room=True)
    ChatRoomParticipantFactory(room=room_5, profile=profile_3)

    MessageFactory(room=room_2, profile=profile_4)
    MessageFactory(room=room_4, profile=profile_4)
    MessageFactory(room=room_5, profile=profile_3)

    django_client.force_login(user_1)
    response = graphql_query(
        PROFILE_ROOMS_GRAPHQL,
        variables={"profileId": profile_1.relay_id, "archived": True, "q": "11"},
        client=django_client,
    )
    content = response.json()

    rooms = content["data"]["profile"]["chatRooms"]["edges"]
    assert len(rooms) == 2
    room_ids = [room["node"]["id"] for room in rooms]
    assert room_1.relay_id not in room_ids  # room name '11th street' but not archived
    assert room_2.relay_id not in room_ids  # room name 'Shrek'
    assert room_3.relay_id not in room_ids  # room name '10000 BC'
    assert room_4.relay_id in room_ids  # room name '112358'
    assert room_5.relay_id in room_ids  # room name 'Oceans 11'


def test_cant_list_rooms_if_not_participating(graphql_user_client) -> None:
    user = UserFactory()

    user_room = ChatRoomFactory(created_by=user)

    ChatRoomParticipantFactory(profile=user.profile, room=user_room)

    response = graphql_user_client(
        USER_ROOMS_GRAPHQL,
        variables={},
    )

    content = response.json()

    assert len(content["data"]["me"]["profile"]["chatRooms"]["edges"]) == 0


def test_rooms_list_are_ordered_by_last_message_time(
    graphql_user_client, django_user_client
) -> None:
    user = UserFactory()
    user_2 = UserFactory()
    user_3 = UserFactory()

    room = ChatRoomFactory(created_by=user)
    room_2 = ChatRoomFactory(created_by=user_2)
    room_3 = ChatRoomFactory(created_by=user_3)

    ChatRoomParticipantFactory(profile=user.profile, room=room)
    ChatRoomParticipantFactory(profile=django_user_client.user.profile, room=room)
    ChatRoomParticipantFactory(profile=user_2.profile, room=room_2)
    ChatRoomParticipantFactory(profile=django_user_client.user.profile, room=room_2)
    ChatRoomParticipantFactory(profile=user_3.profile, room=room_3)
    ChatRoomParticipantFactory(profile=django_user_client.user.profile, room=room_3)

    # Add messages in order: room_3 (oldest), room (middle), room_2 (newest)
    # This creates the last_message_time ordering we want to test
    MessageFactory(room=room_3, profile=user_3.profile)
    MessageFactory(room=room, profile=user.profile)
    MessageFactory(room=room_2, profile=user_2.profile)

    room_id = room.relay_id
    room_2_id = room_2.relay_id
    room_3_id = room_3.relay_id

    response = graphql_user_client(
        USER_ROOMS_GRAPHQL,
        variables={},
    )

    content = response.json()

    assert len(content["data"]["me"]["profile"]["chatRooms"]["edges"]) == 3
    assert content["data"]["me"]["profile"]["chatRooms"]["edges"][0]["node"]["id"] == room_2_id
    assert content["data"]["me"]["profile"]["chatRooms"]["edges"][1]["node"]["id"] == room_id
    assert content["data"]["me"]["profile"]["chatRooms"]["edges"][2]["node"]["id"] == room_3_id


def test_can_list_messages_from_participating_room(graphql_user_client, django_user_client) -> None:
    band = ProfileFactory()
    room = ChatRoomFactory(created_by=band.owner)

    ChatRoomParticipantFactory(profile=django_user_client.user.profile, room=room)
    ChatRoomParticipantFactory(profile=band, room=room)

    message_1 = MessageFactory(room=room, profile=band)
    message_2 = MessageFactory(room=room, profile=band)

    response = graphql_user_client(ROOM_GRAPHQL, variables={"roomId": room.relay_id})

    content = response.json()

    assert len(content["data"]["chatRoom"]["allMessages"]["edges"]) == 2
    assert (
        content["data"]["chatRoom"]["allMessages"]["edges"][0]["node"]["content"]
        == message_1.content
    )
    assert (
        content["data"]["chatRoom"]["allMessages"]["edges"][1]["node"]["content"]
        == message_2.content
    )


def test_cant_list_messages_from_non_participating_room(graphql_user_client) -> None:
    user = UserFactory()
    room = ChatRoomFactory(created_by=user)

    ChatRoomParticipantFactory(profile=user.profile, room=room)

    MessageFactory(room=room, profile=user.profile)
    MessageFactory(room=room, profile=user.profile)

    response = graphql_user_client(ROOM_GRAPHQL, variables={"roomId": room.relay_id})

    content = response.json()
    assert content["data"]["chatRoom"] is None


ROOM_NODE_GRAPHQL = """
    query RoomNode($id: ID!) {
        node(id: $id) {
            ... on ChatRoom {
                id
            }
        }
    }
"""


def test_anonymous_user_cant_fetch_room_node(graphql_client) -> None:
    # Regression: the view_chatroom permission check raised TypeError for an anonymous user
    # (Sentry BASEAPP-BACKEND-TEMPLATE-GD) instead of hiding the room.
    user = UserFactory()
    room = ChatRoomFactory(created_by=user)
    ChatRoomParticipantFactory(profile=user.profile, room=room)

    response = graphql_client(ROOM_NODE_GRAPHQL, variables={"id": room.relay_id})

    content = response.json()
    assert "errors" not in content
    assert content["data"]["node"] is None


def test_user_cant_list_rooms_if_blocked(graphql_user_client, django_user_client) -> None:
    band = ProfileFactory()
    room = ChatRoomFactory(created_by=django_user_client.user)

    ChatRoomParticipantFactory(profile=django_user_client.user.profile, room=room)
    ChatRoomParticipantFactory(profile=band, room=room)

    response = graphql_user_client(
        USER_ROOMS_GRAPHQL,
        variables={},
    )
    content = response.json()
    assert len(content["data"]["me"]["profile"]["chatRooms"]["edges"]) == 1

    BlockFactory(actor=band, target=django_user_client.user.profile)

    response = graphql_user_client(
        USER_ROOMS_GRAPHQL,
        variables={},
    )
    content = response.json()
    assert len(content["data"]["me"]["profile"]["chatRooms"]["edges"]) == 0


def test_user_can_list_rooms_that_are_not_blocked(graphql_user_client, django_user_client) -> None:
    band = ProfileFactory()
    user_2 = UserFactory()

    room = ChatRoomFactory(created_by=django_user_client.user)
    room_2 = ChatRoomFactory(created_by=user_2, last_message_time=timezone.now())

    ChatRoomParticipantFactory(profile=django_user_client.user.profile, room=room)
    ChatRoomParticipantFactory(profile=band, room=room)

    ChatRoomParticipantFactory(profile=user_2.profile, room=room_2)
    ChatRoomParticipantFactory(profile=django_user_client.user.profile, room=room_2)

    # Add message to room_2 so it's visible to django_user_client who didn't create it
    MessageFactory(room=room_2, profile=user_2.profile)

    response = graphql_user_client(
        USER_ROOMS_GRAPHQL,
        variables={},
    )
    content = response.json()
    assert len(content["data"]["me"]["profile"]["chatRooms"]["edges"]) == 2

    BlockFactory(actor=django_user_client.user.profile, target=band)

    response = graphql_user_client(
        USER_ROOMS_GRAPHQL,
        variables={},
    )
    content = response.json()
    assert len(content["data"]["me"]["profile"]["chatRooms"]["edges"]) == 1


def test_user_cant_open_room_if_blocked(graphql_user_client, django_user_client) -> None:
    band = ProfileFactory()
    room = ChatRoomFactory(created_by=django_user_client.user)

    ChatRoomParticipantFactory(profile=django_user_client.user.profile, room=room)
    ChatRoomParticipantFactory(profile=band, room=room)

    response = graphql_user_client(ROOM_GRAPHQL, variables={"roomId": room.relay_id})
    content = response.json()

    assert content["data"]["chatRoom"] is not None

    BlockFactory(actor=band, target=django_user_client.user.profile)

    response = graphql_user_client(ROOM_GRAPHQL, variables={"roomId": room.relay_id})
    content = response.json()
    assert content["data"]["chatRoom"] is None


def test_new_participant_cant_list_previous_messages_when_joining_group_room(
    graphql_user_client, django_user_client, django_client
) -> None:
    with freeze_time("2024-12-01 10:00:00") as frozen_time:
        existing_profile_1 = ProfileFactory()
        existing_profile_2 = ProfileFactory()
        room = ChatRoomFactory(created_by=existing_profile_1.owner, participants_count=2)

        ChatRoomParticipantFactory(
            profile=existing_profile_1, room=room, accepted_at=timezone.now()
        )
        ChatRoomParticipantFactory(
            profile=existing_profile_2, room=room, accepted_at=timezone.now()
        )

        MessageFactory(room=room, profile=existing_profile_1)
        MessageFactory(room=room, profile=existing_profile_2)

        frozen_time.move_to(timezone.now() + timedelta(hours=1, minutes=5))

        ChatRoomParticipantFactory(
            profile=django_user_client.user.profile, room=room, accepted_at=timezone.now()
        )
        room.participants_count = 3
        room.is_group = True
        room.save()
        room.refresh_from_db()

        MessageFactory(room=room, profile=existing_profile_1)
        MessageFactory(room=room, profile=existing_profile_2)

        response = graphql_user_client(ROOM_GRAPHQL, variables={"roomId": room.relay_id})

        content = response.json()

        assert len(content["data"]["chatRoom"]["allMessages"]["edges"]) == 2

        django_client.force_login(existing_profile_1.owner)

        response = graphql_query(
            ROOM_GRAPHQL, variables={"roomId": room.relay_id}, client=django_client
        )

        content = response.json()

        assert len(content["data"]["chatRoom"]["allMessages"]["edges"]) == 4


def test_filter_participants_by_name(django_client) -> None:
    user = UserFactory(first_name="Alice", last_name="Test")
    profile_1 = ProfileFactory(name="John Doe")
    profile_2 = ProfileFactory(name="Jane Smith")
    profile_3 = ProfileFactory(name="Bob Johnson")

    room = ChatRoomFactory(created_by=user, is_group=True)

    ChatRoomParticipantFactory(room=room, profile=user.profile)
    ChatRoomParticipantFactory(room=room, profile=profile_1)
    ChatRoomParticipantFactory(room=room, profile=profile_2)
    ChatRoomParticipantFactory(room=room, profile=profile_3)

    django_client.force_login(user)

    # Test filtering by "john" - should return John Doe and Bob Johnson
    response = graphql_query(
        ROOM_PARTICIPANTS_GRAPHQL,
        variables={"roomId": room.relay_id, "q": "john"},
        client=django_client,
    )

    content = response.json()
    participants = content["data"]["chatRoom"]["participants"]["edges"]

    assert len(participants) == 2
    participant_names = {p["node"]["profile"]["name"] for p in participants}
    assert participant_names == {"John Doe", "Bob Johnson"}

    # Test filtering by "jane" - should return only Jane Smith
    response = graphql_query(
        ROOM_PARTICIPANTS_GRAPHQL,
        variables={"roomId": room.relay_id, "q": "jane"},
        client=django_client,
    )

    content = response.json()
    participants = content["data"]["chatRoom"]["participants"]["edges"]

    assert len(participants) == 1
    assert participants[0]["node"]["profile"]["name"] == "Jane Smith"

    # Test without filter - should return all 4 participants
    response = graphql_query(
        ROOM_PARTICIPANTS_GRAPHQL,
        variables={"roomId": room.relay_id},
        client=django_client,
    )

    content = response.json()
    participants = content["data"]["chatRoom"]["participants"]["edges"]

    assert len(participants) == 4

    # Test with non-matching query - should return empty
    response = graphql_query(
        ROOM_PARTICIPANTS_GRAPHQL,
        variables={"roomId": room.relay_id, "q": "xyz"},
        client=django_client,
    )

    content = response.json()
    participants = content["data"]["chatRoom"]["participants"]["edges"]

    assert len(participants) == 0


def test_sender_sees_empty_1on1_chat_but_recipient_does_not(
    graphql_user_client, django_user_client, django_client
) -> None:
    """
    Test that:
    - Sender sees empty 1-on-1 chat room in their chat list
    - Recipient does NOT see empty 1-on-1 chat room until a message is sent
    """
    sender = django_user_client.user
    recipient = UserFactory()

    # Sender creates a 1-on-1 chat room but doesn't send a message
    empty_room = ChatRoomFactory(
        created_by=sender, created_by_profile=sender.profile, is_group=False
    )
    ChatRoomParticipantFactory(room=empty_room, profile=sender.profile)
    ChatRoomParticipantFactory(room=empty_room, profile=recipient.profile)

    # Sender should see the empty chat room
    response = graphql_user_client(
        PROFILE_ROOMS_GRAPHQL,
        variables={"profileId": sender.profile.relay_id},
    )

    content = response.json()
    assert len(content["data"]["profile"]["chatRooms"]["edges"]) == 1

    # Recipient should NOT see the empty chat room
    django_client.force_login(recipient)
    response = graphql_query(
        PROFILE_ROOMS_GRAPHQL,
        variables={"profileId": recipient.profile.relay_id},
        client=django_client,
    )

    content = response.json()
    assert len(content["data"]["profile"]["chatRooms"]["edges"]) == 0

    # Now sender sends a message
    MessageFactory(room=empty_room, profile=sender.profile)

    # Recipient should NOW see the chat room with a message
    response = graphql_query(
        PROFILE_ROOMS_GRAPHQL,
        variables={"profileId": recipient.profile.relay_id},
        client=django_client,
    )

    content = response.json()
    assert len(content["data"]["profile"]["chatRooms"]["edges"]) == 1


def test_group_chats_visible_to_all_participants_even_when_empty(
    graphql_user_client, django_user_client, django_client
) -> None:
    """
    Test that group chats are visible to all participants even if empty
    (filtering only applies to 1-on-1 chats)
    """
    creator = django_user_client.user
    participant1 = UserFactory()
    participant2 = UserFactory()

    # Create an empty group chat
    group_room = ChatRoomFactory(
        created_by=creator, created_by_profile=creator.profile, is_group=True
    )
    ChatRoomParticipantFactory(room=group_room, profile=creator.profile)
    ChatRoomParticipantFactory(room=group_room, profile=participant1.profile)
    ChatRoomParticipantFactory(room=group_room, profile=participant2.profile)

    # Creator should see it
    response = graphql_user_client(
        PROFILE_ROOMS_GRAPHQL,
        variables={"profileId": creator.profile.relay_id},
    )

    content = response.json()
    assert len(content["data"]["profile"]["chatRooms"]["edges"]) == 1

    # Participant 1 should see it even though they didn't create it
    django_client.force_login(participant1)
    response = graphql_query(
        PROFILE_ROOMS_GRAPHQL,
        variables={"profileId": participant1.profile.relay_id},
        client=django_client,
    )

    content = response.json()
    assert len(content["data"]["profile"]["chatRooms"]["edges"]) == 1

    # Participant 2 should also see it
    django_client.force_login(participant2)
    response = graphql_query(
        PROFILE_ROOMS_GRAPHQL,
        variables={"profileId": participant2.profile.relay_id},
        client=django_client,
    )

    content = response.json()
    assert len(content["data"]["profile"]["chatRooms"]["edges"]) == 1


def test_resolve_title_for_1on1_chat_returns_other_participant_name(django_client) -> None:
    """
    Test that resolve_title returns the other participant's profile name for 1-on-1 chats
    """
    user1 = UserFactory()
    user2 = UserFactory()
    user2.profile.name = "Batman"
    user2.profile.save()

    room = ChatRoomFactory(created_by=user1, is_group=False)
    ChatRoomParticipantFactory(room=room, profile=user1.profile)
    ChatRoomParticipantFactory(room=room, profile=user2.profile)

    django_client.force_login(user1)
    response = graphql_query(
        ROOM_TITLE_GRAPHQL,
        variables={"roomId": room.relay_id},
        client=django_client,
    )

    content = response.json()
    assert content["data"]["chatRoom"]["title"] == "Batman"


def test_resolve_title_for_group_chat_returns_group_title(django_client) -> None:
    """
    Test that resolve_title returns the group title for group chats
    """
    user1 = UserFactory()
    user2 = UserFactory()

    room = ChatRoomFactory(created_by=user1, is_group=True, title="Justice League")
    ChatRoomParticipantFactory(room=room, profile=user1.profile)
    ChatRoomParticipantFactory(room=room, profile=user2.profile)

    django_client.force_login(user1)
    response = graphql_query(
        ROOM_TITLE_GRAPHQL,
        variables={"roomId": room.relay_id},
        client=django_client,
    )

    content = response.json()
    assert content["data"]["chatRoom"]["title"] == "Justice League"


def test_resolve_title_returns_none_when_other_participant_has_no_profile(django_client) -> None:
    """
    Test that resolve_title returns None when other participant exists but has no profile
    """
    user1 = UserFactory()
    user2 = UserFactory()

    room = ChatRoomFactory(created_by=user1, is_group=False)
    ChatRoomParticipantFactory(room=room, profile=user1.profile)
    participant2 = ChatRoomParticipantFactory(room=room, profile=user2.profile)

    # Remove the profile reference to simulate a participant without a profile
    participant2.profile = None
    participant2.save()

    django_client.force_login(user1)
    response = graphql_query(
        ROOM_TITLE_GRAPHQL,
        variables={"roomId": room.relay_id},
        client=django_client,
    )

    content = response.json()
    assert content["data"]["chatRoom"]["title"] is None


def test_resolve_image_for_1on1_chat_returns_other_participant_image(
    django_client, image_djangofile
) -> None:
    """
    Test that resolve_image returns the other participant's profile image for 1-on-1 chats
    """
    user1 = UserFactory()
    user2 = UserFactory()
    user2.profile.image = image_djangofile
    user2.profile.save()

    room = ChatRoomFactory(created_by=user1, is_group=False)
    ChatRoomParticipantFactory(room=room, profile=user1.profile)
    ChatRoomParticipantFactory(room=room, profile=user2.profile)

    django_client.force_login(user1)
    response = graphql_query(
        ROOM_TITLE_AND_IMAGE_GRAPHQL,
        variables={"roomId": room.relay_id},
        client=django_client,
    )

    content = response.json()
    assert content["data"]["chatRoom"]["image"] is not None
    assert content["data"]["chatRoom"]["image"] is not None
    assert "100x100" in content["data"]["chatRoom"]["image"]


def test_resolve_image_for_group_chat_returns_group_image(django_client, image_djangofile) -> None:
    """
    Test that resolve_image returns the group image for group chats
    """
    user1 = UserFactory()
    user2 = UserFactory()

    room = ChatRoomFactory(created_by=user1, is_group=True, image=image_djangofile)
    ChatRoomParticipantFactory(room=room, profile=user1.profile)
    ChatRoomParticipantFactory(room=room, profile=user2.profile)

    django_client.force_login(user1)
    response = graphql_query(
        ROOM_TITLE_AND_IMAGE_GRAPHQL,
        variables={"roomId": room.relay_id},
        client=django_client,
    )

    content = response.json()
    assert content["data"]["chatRoom"]["image"] is not None
    assert content["data"]["chatRoom"]["image"] is not None
    assert "100x100" in content["data"]["chatRoom"]["image"]


def test_resolve_image_returns_none_when_other_participant_has_no_image(django_client) -> None:
    """
    Test that resolve_image returns None when other participant has no profile image
    """
    user1 = UserFactory()
    user2 = UserFactory()
    # user2.profile.image is None by default

    room = ChatRoomFactory(created_by=user1, is_group=False)
    ChatRoomParticipantFactory(room=room, profile=user1.profile)
    ChatRoomParticipantFactory(room=room, profile=user2.profile)

    django_client.force_login(user1)
    response = graphql_query(
        ROOM_TITLE_AND_IMAGE_GRAPHQL,
        variables={"roomId": room.relay_id},
        client=django_client,
    )

    content = response.json()
    assert content["data"]["chatRoom"]["image"] is None


def test_resolve_image_returns_none_when_other_participant_has_no_profile(django_client) -> None:
    """
    Test that resolve_image returns None when other participant exists but has no profile
    """
    user1 = UserFactory()
    user2 = UserFactory()

    room = ChatRoomFactory(created_by=user1, is_group=False)
    ChatRoomParticipantFactory(room=room, profile=user1.profile)
    participant2 = ChatRoomParticipantFactory(room=room, profile=user2.profile)

    # Remove the profile reference to simulate a participant without a profile
    participant2.profile = None
    participant2.save()

    django_client.force_login(user1)
    response = graphql_query(
        ROOM_TITLE_AND_IMAGE_GRAPHQL,
        variables={"roomId": room.relay_id},
        client=django_client,
    )

    content = response.json()
    assert content["data"]["chatRoom"]["image"] is None


def test_resolve_other_participant_for_1on1_chat_returns_other_participant(django_client) -> None:
    """
    Test that resolve_other_participant returns the other participant for 1-on-1 chats
    """
    user1 = UserFactory()
    user2 = UserFactory()
    user2.profile.name = "Robin"
    user2.profile.save()

    room = ChatRoomFactory(created_by=user1, is_group=False)
    ChatRoomParticipantFactory(room=room, profile=user1.profile)
    participant2 = ChatRoomParticipantFactory(room=room, profile=user2.profile)

    django_client.force_login(user1)
    response = graphql_query(
        ROOM_OTHER_PARTICIPANT_GRAPHQL,
        variables={"roomId": room.relay_id},
        client=django_client,
    )

    content = response.json()
    assert content["data"]["chatRoom"]["otherParticipant"] is not None
    assert content["data"]["chatRoom"]["otherParticipant"]["id"] == participant2.relay_id
    assert content["data"]["chatRoom"]["otherParticipant"]["profile"]["name"] == "Robin"


def test_resolve_other_participant_for_group_chat_returns_none(django_client) -> None:
    """
    Test that resolve_other_participant returns None for group chats
    """
    user1 = UserFactory()
    user2 = UserFactory()
    user3 = UserFactory()

    room = ChatRoomFactory(created_by=user1, is_group=True, title="Batcave")
    ChatRoomParticipantFactory(room=room, profile=user1.profile)
    ChatRoomParticipantFactory(room=room, profile=user2.profile)
    ChatRoomParticipantFactory(room=room, profile=user3.profile)

    django_client.force_login(user1)
    response = graphql_query(
        ROOM_OTHER_PARTICIPANT_GRAPHQL,
        variables={"roomId": room.relay_id},
        client=django_client,
    )

    content = response.json()
    assert content["data"]["chatRoom"]["isGroup"] is True
    assert content["data"]["chatRoom"]["otherParticipant"] is None


def test_resolve_other_participant_returns_none_when_user_not_participant(django_client) -> None:
    """
    Test that resolve_other_participant returns None when current user is not a participant
    """
    user1 = UserFactory()
    user2 = UserFactory()
    user3 = UserFactory()  # Not a participant

    room = ChatRoomFactory(created_by=user1, is_group=False)
    ChatRoomParticipantFactory(room=room, profile=user1.profile)
    ChatRoomParticipantFactory(room=room, profile=user2.profile)

    django_client.force_login(user3)
    response = graphql_query(
        ROOM_OTHER_PARTICIPANT_GRAPHQL,
        variables={"roomId": room.relay_id},
        client=django_client,
    )

    content = response.json()
    # User3 doesn't have permission to view the room
    assert content["data"]["chatRoom"] is None


def test_resolve_other_participant_excludes_current_user(django_client) -> None:
    """
    Test that resolve_other_participant properly excludes the current user's profile
    """
    user1 = UserFactory()
    user1.profile.name = "Alfred"
    user1.profile.save()

    user2 = UserFactory()
    user2.profile.name = "Bruce Wayne"
    user2.profile.save()

    room = ChatRoomFactory(created_by=user1, is_group=False)
    ChatRoomParticipantFactory(room=room, profile=user1.profile)
    ChatRoomParticipantFactory(room=room, profile=user2.profile)

    # Login as user1
    django_client.force_login(user1)
    response = graphql_query(
        ROOM_OTHER_PARTICIPANT_GRAPHQL,
        variables={"roomId": room.relay_id},
        client=django_client,
    )

    content = response.json()
    assert content["data"]["chatRoom"]["otherParticipant"]["profile"]["name"] == "Bruce Wayne"

    # Login as user2
    django_client.force_login(user2)
    response = graphql_query(
        ROOM_OTHER_PARTICIPANT_GRAPHQL,
        variables={"roomId": room.relay_id},
        client=django_client,
    )

    content = response.json()
    assert content["data"]["chatRoom"]["otherParticipant"]["profile"]["name"] == "Alfred"


def test_resolve_is_sole_admin_returns_false_for_1on1_chat(django_client) -> None:
    """
    Test that resolve_is_sole_admin returns False for 1-on-1 chats
    """
    user1 = UserFactory()
    user2 = UserFactory()

    room = ChatRoomFactory(created_by=user1, is_group=False)
    ChatRoomParticipantFactory(
        room=room, profile=user1.profile, role=ChatRoomParticipant.ChatRoomParticipantRoles.ADMIN
    )
    ChatRoomParticipantFactory(room=room, profile=user2.profile)

    django_client.force_login(user1)
    response = graphql_query(
        ROOM_IS_SOLE_ADMIN_GRAPHQL,
        variables={"roomId": room.relay_id},
        client=django_client,
    )

    content = response.json()
    assert content["data"]["chatRoom"]["isSoleAdmin"] is False


def test_resolve_is_sole_admin_returns_true_when_user_is_only_admin(django_client) -> None:
    """
    Test that resolve_is_sole_admin returns True when current user is the only admin
    """
    user1 = UserFactory()
    user2 = UserFactory()
    user3 = UserFactory()

    room = ChatRoomFactory(created_by=user1, is_group=True, title="Wayne Manor")
    ChatRoomParticipantFactory(
        room=room, profile=user1.profile, role=ChatRoomParticipant.ChatRoomParticipantRoles.ADMIN
    )
    ChatRoomParticipantFactory(
        room=room, profile=user2.profile, role=ChatRoomParticipant.ChatRoomParticipantRoles.MEMBER
    )
    ChatRoomParticipantFactory(
        room=room, profile=user3.profile, role=ChatRoomParticipant.ChatRoomParticipantRoles.MEMBER
    )

    django_client.force_login(user1)
    response = graphql_query(
        ROOM_IS_SOLE_ADMIN_GRAPHQL,
        variables={"roomId": room.relay_id},
        client=django_client,
    )

    content = response.json()
    assert content["data"]["chatRoom"]["isSoleAdmin"] is True


def test_resolve_is_sole_admin_returns_false_when_multiple_admins(django_client) -> None:
    """
    Test that resolve_is_sole_admin returns False when there are multiple admins
    """
    user1 = UserFactory()
    user2 = UserFactory()
    user3 = UserFactory()

    room = ChatRoomFactory(created_by=user1, is_group=True, title="Justice League")
    ChatRoomParticipantFactory(
        room=room, profile=user1.profile, role=ChatRoomParticipant.ChatRoomParticipantRoles.ADMIN
    )
    ChatRoomParticipantFactory(
        room=room, profile=user2.profile, role=ChatRoomParticipant.ChatRoomParticipantRoles.ADMIN
    )
    ChatRoomParticipantFactory(
        room=room, profile=user3.profile, role=ChatRoomParticipant.ChatRoomParticipantRoles.MEMBER
    )

    django_client.force_login(user1)
    response = graphql_query(
        ROOM_IS_SOLE_ADMIN_GRAPHQL,
        variables={"roomId": room.relay_id},
        client=django_client,
    )

    content = response.json()
    assert content["data"]["chatRoom"]["isSoleAdmin"] is False


def test_resolve_is_sole_admin_returns_false_when_user_is_not_admin(django_client) -> None:
    """
    Test that resolve_is_sole_admin returns False when current user is not an admin
    """
    user1 = UserFactory()
    user2 = UserFactory()

    room = ChatRoomFactory(created_by=user1, is_group=True, title="Arkham Asylum")
    ChatRoomParticipantFactory(
        room=room, profile=user1.profile, role=ChatRoomParticipant.ChatRoomParticipantRoles.ADMIN
    )
    ChatRoomParticipantFactory(
        room=room, profile=user2.profile, role=ChatRoomParticipant.ChatRoomParticipantRoles.MEMBER
    )

    # Login as user2 who is a member, not admin
    django_client.force_login(user2)
    response = graphql_query(
        ROOM_IS_SOLE_ADMIN_GRAPHQL,
        variables={"roomId": room.relay_id},
        client=django_client,
    )

    content = response.json()
    assert content["data"]["chatRoom"]["isSoleAdmin"] is False


def test_resolve_is_sole_admin_returns_false_when_user_not_participant(django_client) -> None:
    """
    Test that resolve_is_sole_admin returns False when current user is not a participant
    """
    user1 = UserFactory()
    user2 = UserFactory()
    user3 = UserFactory()  # Not a participant

    room = ChatRoomFactory(created_by=user1, is_group=True, title="Secret Hideout")
    ChatRoomParticipantFactory(
        room=room, profile=user1.profile, role=ChatRoomParticipant.ChatRoomParticipantRoles.ADMIN
    )
    ChatRoomParticipantFactory(
        room=room, profile=user2.profile, role=ChatRoomParticipant.ChatRoomParticipantRoles.MEMBER
    )

    django_client.force_login(user3)
    response = graphql_query(
        ROOM_IS_SOLE_ADMIN_GRAPHQL,
        variables={"roomId": room.relay_id},
        client=django_client,
    )

    content = response.json()
    # User3 doesn't have permission to view the room
    assert content["data"]["chatRoom"] is None


def test_resolve_is_sole_admin_when_admin_leaves_and_another_becomes_sole_admin(
    django_client,
) -> None:
    """
    Test that resolve_is_sole_admin correctly reflects when one admin leaves
    """
    user1 = UserFactory()
    user2 = UserFactory()
    user3 = UserFactory()

    room = ChatRoomFactory(created_by=user1, is_group=True, title="Batcave HQ")
    participant1 = ChatRoomParticipantFactory(
        room=room, profile=user1.profile, role=ChatRoomParticipant.ChatRoomParticipantRoles.ADMIN
    )
    ChatRoomParticipantFactory(
        room=room, profile=user2.profile, role=ChatRoomParticipant.ChatRoomParticipantRoles.ADMIN
    )
    ChatRoomParticipantFactory(
        room=room, profile=user3.profile, role=ChatRoomParticipant.ChatRoomParticipantRoles.MEMBER
    )

    # With 2 admins, user2 is not the sole admin
    django_client.force_login(user2)
    response = graphql_query(
        ROOM_IS_SOLE_ADMIN_GRAPHQL,
        variables={"roomId": room.relay_id},
        client=django_client,
    )

    content = response.json()
    assert content["data"]["chatRoom"]["isSoleAdmin"] is False

    # User1 leaves (or is removed)
    participant1.delete()

    # Now user2 is the sole admin
    response = graphql_query(
        ROOM_IS_SOLE_ADMIN_GRAPHQL,
        variables={"roomId": room.relay_id},
        client=django_client,
    )

    content = response.json()
    assert content["data"]["chatRoom"]["isSoleAdmin"] is True


MANAGEABLE_ROOMS_GRAPHQL = """
    query ManageableRooms($profileId: ID!, $manageable: Boolean, $q: String, $contactId: ID!) {
        profile(id: $profileId) {
            id
            ... on ChatRoomsInterface {
                chatRooms(manageable: $manageable, q: $q) {
                    edges {
                        node {
                            id
                            title
                            participantsCount
                            isParticipant(profileId: $contactId)
                        }
                    }
                }
            }
        }
    }
"""


def _make_room(profile, role, is_group=True, title=None, members=()) -> AbstractBaseChatRoom:
    room = ChatRoomFactory(is_group=is_group, title=title)
    ChatRoomParticipantFactory(room=room, profile=profile, role=role)
    for member in members:
        ChatRoomParticipantFactory(
            room=room,
            profile=member,
            role=ChatRoomParticipant.ChatRoomParticipantRoles.MEMBER,
        )
    room.participants_count = 1 + len(members)
    room.save(update_fields=["participants_count"])
    return room


def test_manageable_filter_returns_only_admin_group_rooms(
    django_user_client, graphql_user_client
) -> None:
    my_profile = django_user_client.user.profile
    contact = ProfileFactory()
    roles = ChatRoomParticipant.ChatRoomParticipantRoles

    admin_group = _make_room(
        my_profile, roles.ADMIN, title="admin group", members=[ProfileFactory()]
    )
    # member-only group must be excluded
    _make_room(my_profile, roles.MEMBER, title="member group", members=[ProfileFactory()])
    # 1:1 room where user is ADMIN (creators get ADMIN) must be excluded too
    _make_room(my_profile, roles.ADMIN, is_group=False, members=[ProfileFactory()])
    # unrelated group must be excluded
    _make_room(ProfileFactory(), roles.ADMIN, title="other group", members=[ProfileFactory()])

    response = graphql_user_client(
        MANAGEABLE_ROOMS_GRAPHQL,
        variables={
            "profileId": my_profile.relay_id,
            "manageable": True,
            "contactId": contact.relay_id,
        },
    )
    edges = response.json()["data"]["profile"]["chatRooms"]["edges"]
    assert len(edges) == 1
    assert edges[0]["node"]["id"] == admin_group.relay_id
    assert edges[0]["node"]["isParticipant"] is False


def test_manageable_filter_combined_with_q(django_user_client, graphql_user_client) -> None:
    my_profile = django_user_client.user.profile
    contact = ProfileFactory()
    roles = ChatRoomParticipant.ChatRoomParticipantRoles

    matching = _make_room(my_profile, roles.ADMIN, title="Book club", members=[ProfileFactory()])
    _make_room(my_profile, roles.ADMIN, title="Hiking crew", members=[ProfileFactory()])

    response = graphql_user_client(
        MANAGEABLE_ROOMS_GRAPHQL,
        variables={
            "profileId": my_profile.relay_id,
            "manageable": True,
            "q": "book",
            "contactId": contact.relay_id,
        },
    )
    edges = response.json()["data"]["profile"]["chatRooms"]["edges"]
    assert len(edges) == 1
    assert edges[0]["node"]["id"] == matching.relay_id


def test_manageable_false_returns_all_member_rooms(django_user_client, graphql_user_client) -> None:
    my_profile = django_user_client.user.profile
    contact = ProfileFactory()
    roles = ChatRoomParticipant.ChatRoomParticipantRoles

    _make_room(my_profile, roles.ADMIN, title="admin group", members=[ProfileFactory()])
    _make_room(my_profile, roles.MEMBER, title="member group", members=[ProfileFactory()])

    response = graphql_user_client(
        MANAGEABLE_ROOMS_GRAPHQL,
        variables={
            "profileId": my_profile.relay_id,
            "manageable": False,
            "contactId": contact.relay_id,
        },
    )
    edges = response.json()["data"]["profile"]["chatRooms"]["edges"]
    assert len(edges) == 2


def test_is_participant_true_for_member_false_for_non_member(
    django_user_client, graphql_user_client
) -> None:
    my_profile = django_user_client.user.profile
    contact = ProfileFactory()
    roles = ChatRoomParticipant.ChatRoomParticipantRoles

    room_with_contact = _make_room(my_profile, roles.ADMIN, title="with contact", members=[contact])
    room_without_contact = _make_room(
        my_profile, roles.ADMIN, title="without contact", members=[ProfileFactory()]
    )

    response = graphql_user_client(
        MANAGEABLE_ROOMS_GRAPHQL,
        variables={
            "profileId": my_profile.relay_id,
            "manageable": True,
            "contactId": contact.relay_id,
        },
    )
    edges = response.json()["data"]["profile"]["chatRooms"]["edges"]
    by_id = {edge["node"]["id"]: edge["node"]["isParticipant"] for edge in edges}
    assert by_id[room_with_contact.relay_id] is True
    assert by_id[room_without_contact.relay_id] is False


def test_is_participant_with_invalid_profile_id_returns_null(
    django_user_client, graphql_user_client
) -> None:
    my_profile = django_user_client.user.profile
    roles = ChatRoomParticipant.ChatRoomParticipantRoles
    _make_room(my_profile, roles.ADMIN, title="group", members=[ProfileFactory()])

    response = graphql_user_client(
        MANAGEABLE_ROOMS_GRAPHQL,
        variables={
            "profileId": my_profile.relay_id,
            "manageable": True,
            "contactId": "not-a-valid-relay-id",
        },
    )
    edges = response.json()["data"]["profile"]["chatRooms"]["edges"]
    assert len(edges) == 1
    assert edges[0]["node"]["isParticipant"] is None

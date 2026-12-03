from typing import TYPE_CHECKING

import channels_graphql_ws
import graphene
import swapper
from channels.db import database_sync_to_async

from baseapp_core.graphql import get_obj_from_relay_id, get_pk_from_relay_id

if TYPE_CHECKING:
    from django.contrib.auth.models import AbstractBaseUser

Profile = swapper.load_model("baseapp_profiles", "Profile")
ChatRoom = swapper.load_model("baseapp_chats", "ChatRoom")
ChatRoomParticipant = swapper.load_model("baseapp_chats", "ChatRoomParticipant")
Message = swapper.load_model("baseapp_chats", "Message")
profile_app_label = Profile._meta.app_label
MessageObjectType = Message.get_graphql_object_type()
ProfileObjectType = Profile.get_graphql_object_type()
ChatRoomObjectType = ChatRoom.get_graphql_object_type()
ChatRoomParticipantObjectType = ChatRoomParticipant.get_graphql_object_type()


async def can_list_chat_rooms(user: "AbstractBaseUser", profile: Profile) -> bool:
    """
    Whether `user` may follow `profile`'s rooms: act as the profile, and hold
    `baseapp_chats.list_chatrooms` on it, as `Profile.chatRooms` and
    `Profile.unreadMessagesCount` require.
    """
    for perm in (f"{profile_app_label}.use_profile", "baseapp_chats.list_chatrooms"):
        if not await database_sync_to_async(user.has_perm)(perm, profile):
            return False
    return True


class ChatRoomOnRoomUpdate(channels_graphql_ws.Subscription):
    room = graphene.Field(ChatRoomObjectType._meta.connection.Edge)
    removed_participants = graphene.List(ChatRoomParticipantObjectType)
    added_participants = graphene.List(ChatRoomParticipantObjectType)

    class Arguments:
        profile_id = graphene.ID(required=True)

    @staticmethod
    async def subscribe(root, info, profile_id) -> list[str]:
        user = info.context.channels_scope["user"]
        profile = await database_sync_to_async(get_obj_from_relay_id)(info, profile_id)
        if not user.is_authenticated or not profile:
            return []
        if not await can_list_chat_rooms(user, profile):
            return []
        return [str(profile.pk)]

    @staticmethod
    def publish(payload, info, profile_id) -> "ChatRoomOnRoomUpdate":
        return ChatRoomOnRoomUpdate(
            room=ChatRoomObjectType._meta.connection.Edge(node=payload["room"]),
            removed_participants=payload["removed_participants"],
            added_participants=payload["added_participants"],
        )

    @classmethod
    def new_message(cls, message) -> None:
        cls.room_updated(message.room)

    @classmethod
    def room_updated(cls, room, removed_participants=[], added_participants=[]) -> None:
        participant_ids = list(room.participants.values_list("profile_id", flat=True))
        removed_ids = [participant.profile.id for participant in removed_participants]
        for id in participant_ids + removed_ids:
            cls.broadcast(
                group=str(id),
                payload={
                    "room": room,
                    "removed_participants": removed_participants,
                    "added_participants": added_participants,
                },
            )


class ChatRoomOnMessagesCountUpdate(channels_graphql_ws.Subscription):
    profile = graphene.Field(ProfileObjectType)

    class Arguments:
        profile_id = graphene.ID(required=True)

    @staticmethod
    async def subscribe(root, info, profile_id) -> list[str]:
        user = info.context.channels_scope["user"]
        profile = await database_sync_to_async(get_obj_from_relay_id)(info, profile_id)

        if not user.is_authenticated or not profile:
            return []
        if not await can_list_chat_rooms(user, profile):
            return []
        return [profile_id]

    @staticmethod
    def publish(payload, info, profile_id) -> "ChatRoomOnMessagesCountUpdate":
        profile = payload["profile"]

        return ChatRoomOnMessagesCountUpdate(profile=profile)

    @classmethod
    def send_updated_chat_count(cls, profile, profile_id) -> None:
        cls.broadcast(
            group=profile_id,
            payload={"profile": profile},
        )


class ChatRoomOnMessage(channels_graphql_ws.Subscription):
    message = graphene.Field(lambda: MessageObjectType._meta.connection.Edge)

    class Arguments:
        room_id = graphene.ID(required=True)
        profile_id = graphene.ID(required=True)

    @staticmethod
    async def subscribe(root, info, room_id, profile_id) -> list[str]:
        room = await database_sync_to_async(get_obj_from_relay_id)(info, room_id)
        user = info.context.channels_scope["user"]
        profile = await database_sync_to_async(get_obj_from_relay_id)(info, profile_id)

        if not user.is_authenticated or not profile or not room:
            return []

        has_profile_permission = await database_sync_to_async(user.has_perm)(
            f"{profile_app_label}.use_profile", profile
        )
        if not has_profile_permission:
            return []

        is_participant = await database_sync_to_async(
            room.participants.filter(profile=profile).exists
        )()
        if not is_participant:
            return []

        can_view_room = await database_sync_to_async(user.has_perm)(
            "baseapp_chats.view_chatroom", room
        )
        if not can_view_room:
            return []
        return [room_id]

    @staticmethod
    def publish(payload, info, room_id, profile_id) -> "ChatRoomOnMessage | None":
        message = payload["message"]
        user = info.context.channels_scope["user"]

        if not user.is_authenticated:
            return None
        if str(message.profile_id) == str(get_pk_from_relay_id(profile_id)):
            return None

        return ChatRoomOnMessage(message=MessageObjectType._meta.connection.Edge(node=message))

    @classmethod
    def new_message(cls, message, room_id) -> None:
        cls.broadcast(
            group=room_id,
            payload={"message": message},
        )
        ChatRoomOnRoomUpdate.new_message(message=message)

    @classmethod
    def edit_message(cls, message, room_id) -> None:
        cls.broadcast(
            group=room_id,
            payload={"message": message},
        )


class ChatsSubscriptions:
    chat_room_on_message = ChatRoomOnMessage.Field()
    chat_room_on_room_update = ChatRoomOnRoomUpdate.Field()
    chat_room_on_messages_count_update = ChatRoomOnMessagesCountUpdate.Field()

import swapper
from django.apps import apps
from django.contrib.auth.backends import BaseBackend
from django.db import models

from baseapp_core.plugins import shared_services

ChatRoom = swapper.load_model("baseapp_chats", "ChatRoom")
Message = swapper.load_model("baseapp_chats", "Message")
ChatRoomParticipant = swapper.load_model("baseapp_chats", "ChatRoomParticipant")
Profile = swapper.load_model("baseapp_profiles", "Profile")
profile_app_label = Profile._meta.app_label
chat_room_app_label = ChatRoom._meta.app_label
REPORT_CHATROOM_PERMISSION = f"{chat_room_app_label}.report_chatroom"


class ChatsPermissionsBackend(BaseBackend):
    def can_add_chatroom(self, user_obj, obj) -> bool:
        if isinstance(obj, dict):
            participants = obj["participants"]
            current_profile = obj["profile"]

            if len(participants) < 2:
                return False

            if current_profile:
                my_profile_ids = [current_profile.id]
            else:
                my_profile_ids = Profile.objects.filter_user_profiles(user_obj).values_list(
                    "id", flat=True
                )

            participant_profile_ids = [participant.pk for participant in participants]

            if service := shared_services.get("blocks.lookup"):
                if service.has_block_between(my_profile_ids, participant_profile_ids):
                    return False

            return True

    def can_modify_chatroom(self, user_obj, obj) -> bool:
        if isinstance(obj, dict):
            room = obj["room"]
            is_leaving_chatroom = obj.get("is_leaving_chatroom", False)
            add_participants = obj.get("add_participants", None)
            current_profile = obj.get("profile", None)
            modify_image = obj.get("modify_image", False)
            modify_title = obj.get("modify_title", False)

            if not getattr(room, "is_group", False) or not current_profile:
                return False

            chat_room_participant = ChatRoomParticipant.objects.filter(
                room=room, profile_id=current_profile.pk
            ).first()

            if not chat_room_participant:
                return False

            if (
                is_leaving_chatroom
                and not modify_image
                and not modify_title
                and not add_participants
            ):
                return True

            if chat_room_participant.role != ChatRoomParticipant.ChatRoomParticipantRoles.ADMIN:
                return False

            return True

    def has_perm(self, user_obj, perm, obj=None) -> bool | None:
        if perm == "baseapp_chats.add_chatroom" and user_obj.is_authenticated:
            return self.can_add_chatroom(user_obj, obj)
        if perm == "baseapp_chats.add_chatroom_with_profile":
            return user_obj.has_perm(f"{profile_app_label}.use_profile", obj)
        if perm == "baseapp_chats.delete_chat":
            if isinstance(obj, ChatRoom):
                return obj.user_id == user_obj.id or user_obj.has_perm(
                    f"{profile_app_label}.use_profile", obj.actor
                )
        if perm == "baseapp_chats.modify_chatroom":
            return self.can_modify_chatroom(user_obj, obj)
        if perm == "baseapp_chats.view_chatroom":
            my_profile_ids = Profile.objects.filter_user_profiles(user_obj).values_list(
                "id", flat=True
            )

            if not obj.participants.filter(models.Q(profile_id__in=my_profile_ids)).exists():
                return False

            participant_profile_ids = obj.participants.values_list("profile_id", flat=True)

            if service := shared_services.get("blocks.lookup"):
                if service.has_block_between(my_profile_ids, participant_profile_ids):
                    return False

            return obj.participants.filter(profile_id__in=my_profile_ids).exists()

        if perm == REPORT_CHATROOM_PERMISSION and isinstance(obj, ChatRoom):
            # Any participant who can see the room (group or 1:1) can report it.
            return (
                apps.is_installed("baseapp_reports")
                and user_obj.is_authenticated
                and user_obj.has_perm("baseapp_chats.view_chatroom", obj)
            )

        if perm == "baseapp_chats.list_chatrooms":
            return obj.check_if_member(user_obj)

        if perm == "baseapp_chats.add_message":
            current_profile = obj["profile"]
            room = obj["room"]

            if current_profile:
                my_profile_ids = [current_profile.id]
            else:
                my_profile_ids = Profile.objects.filter_user_profiles(user_obj).values_list(
                    "id", flat=True
                )

            participant_profile_ids = room.participants.values_list("profile_id", flat=True)

            if service := shared_services.get("blocks.lookup"):
                if service.has_block_between(my_profile_ids, participant_profile_ids):
                    return False

            return room.participants.filter(profile_id__in=my_profile_ids).exists()

        if (
            perm == "baseapp_chats.change_message" or perm == "baseapp_chats.delete_message"
        ) and user_obj.is_authenticated:
            profile = obj.get("profile", None)
            message = obj.get("message", None)
            if profile and message and isinstance(message, Message):
                return profile.id == message.profile.id

            return False

from collections.abc import Iterable
from typing import Any

import swapper
from django.conf import settings
from django.contrib.auth import get_user_model
from django.db.models import Model
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from baseapp_core.plugins import shared_services
from baseapp_notifications.push import truncate_snippet

CONTENT_LINKED_PROFILE_ACTOR = "{content_linked_profile_actor}"
CONTENT_LINKED_PROFILE_TARGET = "{content_linked_profile_target}"

SYSTEM_MESSAGE_GROUP_CREATED = CONTENT_LINKED_PROFILE_ACTOR + ' created group "{title}"'
SYSTEM_MESSAGE_GROUP_RENAMED = CONTENT_LINKED_PROFILE_ACTOR + ' changed the group name to "{title}"'
SYSTEM_MESSAGE_GROUP_IMAGE_CHANGED = CONTENT_LINKED_PROFILE_ACTOR + " changed the group image"
SYSTEM_MESSAGE_PARTICIPANT_ADDED = (
    CONTENT_LINKED_PROFILE_ACTOR + " added " + CONTENT_LINKED_PROFILE_TARGET
)
SYSTEM_MESSAGE_PARTICIPANT_REMOVED = (
    CONTENT_LINKED_PROFILE_ACTOR + " removed " + CONTENT_LINKED_PROFILE_TARGET
)
SYSTEM_MESSAGE_PARTICIPANT_LEFT = CONTENT_LINKED_PROFILE_ACTOR + " has left the group"
SYSTEM_MESSAGE_MADE_ADMIN = (
    CONTENT_LINKED_PROFILE_ACTOR + " made " + CONTENT_LINKED_PROFILE_TARGET + " an admin"
)

Message = swapper.load_model("baseapp_chats", "Message")
MessageStatus = swapper.load_model("baseapp_chats", "MessageStatus")
UnreadMessageCount = swapper.load_model("baseapp_chats", "UnreadMessageCount")
Verbs = Message.Verbs
MessageType = Message.MessageType

User = get_user_model()


def send_message(
    room,
    profile,
    user,
    content,
    content_linked_profile_actor=None,
    content_linked_profile_target=None,
    room_id=None,
    message_type=MessageType.USER_MESSAGE,
    verb=Verbs.SENT_MESSAGE,
    action_object=None,
    extra_data=None,
    in_reply_to=None,
) -> "Message":
    message = Message.objects.create(
        user=user,
        profile=profile,
        content=content,
        content_linked_profile_actor=content_linked_profile_actor,
        content_linked_profile_target=content_linked_profile_target,
        room=room,
        message_type=message_type,
        verb=verb,
        in_reply_to=in_reply_to,
        action_object=action_object,
        extra_data=extra_data,
    )
    from baseapp_chats.graphql.subscriptions import ChatRoomOnMessage

    room.last_message_time = message.created
    room.last_message = message
    room.save()

    ChatRoomOnMessage.new_message(room_id=room_id or room.relay_id, message=message)

    return message


def add_profiles_to_room(room: Model, profile_pks: Iterable[int | str]) -> list[Model]:
    """Add profiles as MEMBER participants to a room, silently skipping existing members.

    Returns the created ChatRoomParticipant rows. Callers own the update of
    room.participants_count. The check-then-insert is only idempotent while the
    room row is locked — callers that can run concurrently must hold a lock on
    the room (e.g. select_for_update) before calling.
    """
    ChatRoomParticipant = swapper.load_model("baseapp_chats", "ChatRoomParticipant")

    unique_profile_pks = {int(pk) for pk in profile_pks}
    existing_profile_pks = set(
        ChatRoomParticipant.objects.filter(
            room=room, profile__pk__in=unique_profile_pks
        ).values_list("profile__pk", flat=True)
    )

    new_profile_pks = unique_profile_pks - existing_profile_pks

    return ChatRoomParticipant.objects.bulk_create(
        [
            ChatRoomParticipant(
                profile_id=profile_pk,
                room=room,
                role=ChatRoomParticipant.ChatRoomParticipantRoles.MEMBER,
                accepted_at=timezone.now(),
            )
            for profile_pk in new_profile_pks
        ]
    )


def escape_format_braces(value: str) -> str:
    """Escape { and } so value is safe to embed in a str.format() template."""
    return value.replace("{", "{{").replace("}", "}}")


def send_system_message(
    room: Model,
    content: str,
    actor: Model | None = None,
    target: Model | None = None,
    extra_data: dict[str, Any] | None = None,
) -> Any:
    """Create a SYSTEM_GENERATED message, wrapping the send_message boilerplate."""
    if not getattr(settings, "BASEAPP_CHATS_ENABLE_SYSTEM_MESSAGES", True):
        return None
    return send_message(
        room=room,
        profile=None,
        user=None,
        message_type=MessageType.SYSTEM_GENERATED,
        content=content,
        content_linked_profile_actor=actor,
        content_linked_profile_target=target,
        extra_data=extra_data,
    )


def send_chatroom_update_system_messages(
    room: Model,
    actor: Model,
    *,
    new_title: str | None = None,
    title_changed: bool = False,
    image_changed: bool = False,
    added_participants: Iterable[Any] = (),
    removed_participants: Iterable[Any] = (),
    is_leaving: bool = False,
) -> None:
    """Emit the SYSTEM_GENERATED messages describing what changed during a group update."""
    if title_changed and new_title:
        safe_title = escape_format_braces(new_title)
        send_system_message(
            room, SYSTEM_MESSAGE_GROUP_RENAMED.replace("{title}", safe_title), actor=actor
        )

    if image_changed:
        send_system_message(room, SYSTEM_MESSAGE_GROUP_IMAGE_CHANGED, actor=actor)

    for participant in added_participants:
        send_system_message(
            room, SYSTEM_MESSAGE_PARTICIPANT_ADDED, actor=actor, target=participant.profile
        )

    if is_leaving:
        send_system_message(room, SYSTEM_MESSAGE_PARTICIPANT_LEFT, actor=actor)
    else:
        for participant in removed_participants:
            send_system_message(
                room, SYSTEM_MESSAGE_PARTICIPANT_REMOVED, actor=actor, target=participant.profile
            )


DEFAULT_ROOM_URL_TEMPLATE = "{front_url}/chat?roomId={room_id}"


def get_chat_room_url(room: Model) -> str:
    """
    Front-end URL of `room`, built from `BASEAPP_CHATS_ROOM_URL_TEMPLATE`.

    The template gets `{front_url}` (`settings.FRONT_URL`) and `{room_id}` (the room's relay
    id), e.g. "{front_url}/messages/{room_id}".
    """
    template = getattr(settings, "BASEAPP_CHATS_ROOM_URL_TEMPLATE", DEFAULT_ROOM_URL_TEMPLATE)
    return template.format(front_url=settings.FRONT_URL, room_id=room.relay_id)


def send_new_chat_message_notification(room, message, info) -> None:
    if service := shared_services.get("notifications"):
        notification_url = get_chat_room_url(room)
        for participant in room.participants.all():
            recipients = participant.profile.get_all_users()
            for recipient in recipients:
                service.send_notification(
                    add_to_history=False,
                    send_email=False,
                    send_push=True,
                    sender=message.profile,
                    recipient=recipient,
                    verb="CHATS.NEW_CHAT_MESSAGE",
                    action_object=message,
                    target=room,
                    level="info",
                    description=_("You got a new message"),
                    notification_url=notification_url,
                    profile_id=participant.profile.relay_id,
                    push_title=str(message.profile),
                    push_description=truncate_snippet(message.content),
                )

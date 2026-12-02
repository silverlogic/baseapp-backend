from unittest import mock

import pytest
import swapper

from baseapp_chats.utils import get_chat_room_url, send_new_chat_message_notification
from baseapp_profiles.tests.factories import ProfileFactory

from .factories import ChatRoomFactory, ChatRoomParticipantFactory, MessageFactory

pytestmark = pytest.mark.django_db

ChatRoom = swapper.load_model("baseapp_chats", "ChatRoom")
Message = swapper.load_model("baseapp_chats", "Message")
ChatRoomParticipant = swapper.load_model("baseapp_chats", "ChatRoomParticipant")
UnreadMessageCount = swapper.load_model("baseapp_chats", "UnreadMessageCount")
MessageStatus = swapper.load_model("baseapp_chats", "MessageStatus")


def test_last_message_is_set() -> None:
    room = ChatRoomFactory()
    message = MessageFactory(room=room)

    room.refresh_from_db()
    assert room.last_message == message
    assert room.last_message_time == message.created


def test_last_message_deleted_updates_to_previous() -> None:
    room = ChatRoomFactory()
    old_message = MessageFactory(room=room)
    new_message = MessageFactory(room=room)

    room.refresh_from_db()
    assert room.last_message_id == new_message.pk
    assert room.last_message_time == new_message.created

    new_message.delete()
    room.refresh_from_db()
    assert room.last_message_id == old_message.pk
    assert room.last_message_time == old_message.created


def test_last_message_deleted_clears_fields_when_no_previous() -> None:
    room = ChatRoomFactory()
    message = MessageFactory(room=room)

    room.refresh_from_db()
    assert room.last_message_id == message.pk

    message.delete()
    room.refresh_from_db()
    assert room.last_message_id is None
    assert room.last_message_time is None


def test_message_status_are_created() -> None:
    room = ChatRoomFactory()
    participants_count = 2
    ChatRoomParticipantFactory.create_batch(participants_count, room=room)

    message = MessageFactory(room=room)

    assert MessageStatus.objects.filter(message=message).count() == participants_count


def test_sender_status_is_read_and_unread_not_counted() -> None:
    room = ChatRoomFactory()
    sender_profile = ProfileFactory()
    receiver_profile = ProfileFactory()
    ChatRoomParticipantFactory(room=room, profile=sender_profile)
    ChatRoomParticipantFactory(room=room, profile=receiver_profile)

    message = MessageFactory(
        room=room,
        profile=sender_profile,
        user=sender_profile.owner,
    )

    sender_status = MessageStatus.objects.get(message=message, profile=sender_profile)
    other_status = MessageStatus.objects.get(message=message, profile=receiver_profile)

    assert sender_status.is_read is True
    assert other_status.is_read is False
    assert not UnreadMessageCount.objects.filter(profile=sender_profile, room=room).exists()
    assert UnreadMessageCount.objects.get(profile=receiver_profile, room=room).count == 1


def test_does_not_create_message_status_for_system_messages() -> None:
    room = ChatRoomFactory()
    participants_count = 2
    ChatRoomParticipantFactory.create_batch(participants_count, room=room)

    message = MessageFactory(room=room, message_type=Message.MessageType.SYSTEM_GENERATED)

    assert MessageStatus.objects.filter(message=message).count() == 0


def test_unread_message_count_is_incremented() -> None:
    room = ChatRoomFactory()
    participants_count = 2
    participants = ChatRoomParticipantFactory.create_batch(participants_count, room=room)

    MessageFactory(room=room)

    for participant in participants:
        assert UnreadMessageCount.objects.get(profile=participant.profile).count == 1


def test_unread_message_count_increments_one_at_a_time() -> None:
    room = ChatRoomFactory()
    sender = ChatRoomParticipantFactory(room=room)
    receiver = ChatRoomParticipantFactory(room=room)

    MessageFactory(room=room, profile=sender.profile, user=sender.profile.owner)

    unread_count = UnreadMessageCount.objects.get(room=room, profile=receiver.profile)
    assert unread_count.count == 1
    assert not UnreadMessageCount.objects.filter(room=room, profile=sender.profile).exists()

    MessageFactory(room=room, profile=sender.profile, user=sender.profile.owner)

    unread_count.refresh_from_db()
    assert unread_count.count == 2


def test_unread_message_count_is_not_incremented_for_system_messages() -> None:
    room = ChatRoomFactory()
    participants_count = 2
    participants = ChatRoomParticipantFactory.create_batch(participants_count, room=room)

    MessageFactory(room=room, message_type=Message.MessageType.SYSTEM_GENERATED)

    for participant in participants:
        assert UnreadMessageCount.objects.filter(profile=participant.profile).count() == 0


def test_unread_message_count_is_decremented() -> None:
    room = ChatRoomFactory()
    participants_count = 2
    participants = ChatRoomParticipantFactory.create_batch(participants_count, room=room)

    message = MessageFactory(room=room)

    message.statuses.all().update(is_read=True)

    for participant in participants:
        assert UnreadMessageCount.objects.get(profile=participant.profile).count == 0


def test_unread_message_count_decrements_one_at_a_time() -> None:
    room = ChatRoomFactory()
    participant = ChatRoomParticipantFactory(room=room)
    ChatRoomParticipantFactory(room=room)

    MessageFactory(room=room)
    MessageFactory(room=room)

    unread_count = UnreadMessageCount.objects.get(room=room, profile=participant.profile)
    assert unread_count.count == 2

    status = (
        MessageStatus.objects.filter(
            profile=participant.profile,
            message__room=room,
        )
        .order_by("id")
        .first()
    )
    status.is_read = True
    status.save(update_fields=["is_read"])

    unread_count.refresh_from_db()
    assert unread_count.count == 1


def _sent_notification_urls(room, message) -> list[str]:
    service = mock.Mock()
    with mock.patch("baseapp_chats.utils.shared_services") as services:
        services.get.return_value = service
        send_new_chat_message_notification(room, message, info=None)
    return [c.kwargs["notification_url"] for c in service.send_notification.call_args_list]


def test_new_message_notification_links_to_default_room_url(settings) -> None:
    room = ChatRoomFactory()
    ChatRoomParticipantFactory(room=room, profile=ProfileFactory())
    message = MessageFactory(room=room, profile=ProfileFactory())

    urls = _sent_notification_urls(room, message)

    assert urls and set(urls) == {f"{settings.FRONT_URL}/chat?roomId={room.relay_id}"}


def test_new_message_notification_uses_room_url_template(settings) -> None:
    settings.BASEAPP_CHATS_ROOM_URL_TEMPLATE = "{front_url}/messages/{room_id}"
    room = ChatRoomFactory()
    ChatRoomParticipantFactory(room=room, profile=ProfileFactory())
    message = MessageFactory(room=room, profile=ProfileFactory())

    expected = f"{settings.FRONT_URL}/messages/{room.relay_id}"
    assert get_chat_room_url(room) == expected
    urls = _sent_notification_urls(room, message)
    assert urls and set(urls) == {expected}


def test_chat_sender_not_notified(django_capture_on_commit_callbacks) -> None:
    room = ChatRoomFactory()
    sender = ProfileFactory()
    receiver = ProfileFactory()
    ChatRoomParticipantFactory(room=room, profile=sender)
    ChatRoomParticipantFactory(room=room, profile=receiver)
    message = MessageFactory(room=room, profile=sender)

    with mock.patch("baseapp_notifications.tasks.send_push_notification.delay") as delay:
        with django_capture_on_commit_callbacks(execute=True):
            send_new_chat_message_notification(room, message, info=None)

    notified_ids = {c.args[0] for c in delay.call_args_list}
    receiver_user_ids = set(receiver.get_all_users().values_list("pk", flat=True))
    assert receiver_user_ids
    assert delay.called
    assert notified_ids == receiver_user_ids


def test_chat_push_profile_id_is_recipient_profile() -> None:
    room = ChatRoomFactory()
    participant = ChatRoomParticipantFactory(room=room, profile=ProfileFactory())
    message = MessageFactory(room=room, profile=ProfileFactory(), content="y" * 150)

    service = mock.Mock()
    with mock.patch("baseapp_chats.utils.shared_services") as services:
        services.get.return_value = service
        send_new_chat_message_notification(room, message, info=None)

    kwargs_list = [c.kwargs for c in service.send_notification.call_args_list]
    mine = [k for k in kwargs_list if k["profile_id"] == participant.profile.relay_id]
    assert mine
    assert mine[0]["push_title"] == str(message.profile)
    assert mine[0]["push_description"] == "y" * 99 + "…"

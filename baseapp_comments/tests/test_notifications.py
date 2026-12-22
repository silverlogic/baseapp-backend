from types import SimpleNamespace
from unittest import mock
from unittest.mock import patch

import pytest
import swapper
from django.test import override_settings
from django.utils.functional import Promise
from django.utils.translation import override

from baseapp_comments.notifications import (
    send_comment_created_notification,
    send_reply_created_notification,
)
from baseapp_core.tests.factories import UserFactory
from baseapp_profiles.tests.factories import ProfileFactory

from .factories import CommentFactory

pytestmark = pytest.mark.django_db

Comment = swapper.load_model("baseapp_comments", "Comment")
Notification = swapper.load_model("notifications", "Notification")


def test_user_receieve_notification_when_comment_is_created() -> None:
    user = UserFactory()
    friend = UserFactory()

    target = CommentFactory(user=user)

    with override_settings(BASEAPP_COMMENTS_ENABLE_NOTIFICATIONS=True):
        with patch(
            "baseapp_comments.notifications.send_comment_created_notification.delay"
        ) as mock:
            comment = CommentFactory(target=target, user=friend)
            assert mock.called
            assert mock.call_args.args == (comment.pk, user.id)


def test_user_receieve_notification_when_reply_is_created() -> None:
    user = UserFactory()
    friend = UserFactory()

    target = CommentFactory()
    parent = CommentFactory(target=target, user=user)

    with override_settings(BASEAPP_COMMENTS_ENABLE_NOTIFICATIONS=True):
        with patch("baseapp_comments.notifications.send_reply_created_notification.delay") as mock:
            comment = CommentFactory(target=target, user=friend, in_reply_to=parent)
            assert mock.called
            assert mock.call_args.args == (comment.pk,)


def test_comment_created_notification_sends_email_by_default(
    outbox, django_capture_on_commit_callbacks
) -> None:
    user = UserFactory()
    friend = UserFactory()
    target = CommentFactory(user=user)

    with override_settings(
        BASEAPP_COMMENTS_ENABLE_NOTIFICATIONS=True,
        BASEAPP_COMMENTS_NOTIFICATION_CREATED_EMAIL=True,
    ):
        with django_capture_on_commit_callbacks(execute=True):
            CommentFactory(target=target, user=friend)

    assert len(outbox) == 1
    assert outbox[0].to == [user.email]
    assert Notification.objects.filter(recipient=user, verb="COMMENTS.COMMENT_CREATED").exists()


def test_comment_created_notification_skips_email_when_disabled(
    outbox, django_capture_on_commit_callbacks
) -> None:
    user = UserFactory()
    friend = UserFactory()
    target = CommentFactory(user=user)

    with override_settings(
        BASEAPP_COMMENTS_ENABLE_NOTIFICATIONS=True,
        BASEAPP_COMMENTS_NOTIFICATION_CREATED_EMAIL=False,
    ):
        with django_capture_on_commit_callbacks(execute=True):
            CommentFactory(target=target, user=friend)

    assert len(outbox) == 0
    # The in-app notification is unaffected — only the email is suppressed.
    assert Notification.objects.filter(recipient=user, verb="COMMENTS.COMMENT_CREATED").exists()


def test_reply_created_notification_sends_email_by_default(
    outbox, django_capture_on_commit_callbacks
) -> None:
    user = UserFactory()
    friend = UserFactory()
    # Suppress notifications while building the parent, which would otherwise email its target's owner.
    with override_settings(BASEAPP_COMMENTS_ENABLE_NOTIFICATIONS=False):
        target = CommentFactory()
        parent = CommentFactory(target=target, user=user)

    with override_settings(
        BASEAPP_COMMENTS_ENABLE_NOTIFICATIONS=True,
        BASEAPP_COMMENTS_NOTIFICATION_REPLY_EMAIL=True,
    ):
        with django_capture_on_commit_callbacks(execute=True):
            CommentFactory(target=target, user=friend, in_reply_to=parent)

    assert len(outbox) == 1
    assert outbox[0].to == [user.email]
    assert Notification.objects.filter(
        recipient=user, verb="COMMENTS.COMMENT_REPLY_CREATED"
    ).exists()


def test_reply_created_notification_skips_email_when_disabled(
    outbox, django_capture_on_commit_callbacks
) -> None:
    user = UserFactory()
    friend = UserFactory()
    # Suppress notifications while building the parent, which would otherwise email its target's owner.
    with override_settings(BASEAPP_COMMENTS_ENABLE_NOTIFICATIONS=False):
        target = CommentFactory()
        parent = CommentFactory(target=target, user=user)

    with override_settings(
        BASEAPP_COMMENTS_ENABLE_NOTIFICATIONS=True,
        BASEAPP_COMMENTS_NOTIFICATION_REPLY_EMAIL=False,
    ):
        with django_capture_on_commit_callbacks(execute=True):
            CommentFactory(target=target, user=friend, in_reply_to=parent)

    assert len(outbox) == 0
    # The in-app notification is unaffected — only the email is suppressed.
    assert Notification.objects.filter(
        recipient=user, verb="COMMENTS.COMMENT_REPLY_CREATED"
    ).exists()


def _sent_kwargs(task, *args) -> dict:
    service = mock.Mock()
    with (
        mock.patch("baseapp_comments.notifications.shared_services") as services,
        mock.patch.object(
            Comment,
            "url_path",
            new=property(lambda self: SimpleNamespace(path="/posts/1")),
            create=True,
        ),
    ):
        services.get.return_value = service
        task(*args)
    return service.send_notification.call_args.kwargs


def test_comment_created_push_copy() -> None:
    owner = UserFactory()
    target = CommentFactory(user=owner, profile=ProfileFactory())
    comment = CommentFactory(target=target, body="x" * 150, profile=ProfileFactory())

    kwargs = _sent_kwargs(send_comment_created_notification, comment.pk, owner.pk)

    assert kwargs["push_title"] == str(comment.profile)
    assert kwargs["push_description"] == f'Commented: "{comment.body[:99]}…"'
    assert kwargs["notification_url"] == "/posts/1"
    assert kwargs["profile_id"] == target.profile.relay_id
    assert "extra" not in kwargs


def test_reply_push_copy() -> None:
    owner = UserFactory()
    target = CommentFactory()
    parent = CommentFactory(target=target, user=owner, profile=ProfileFactory())
    reply = CommentFactory(
        target=target, in_reply_to=parent, body="short", profile=ProfileFactory()
    )

    kwargs = _sent_kwargs(send_reply_created_notification, reply.pk)

    assert kwargs["push_title"] == str(reply.profile)
    assert kwargs["push_description"] == 'Replied: "short"'
    assert kwargs["notification_url"] == "/posts/1"
    assert kwargs["profile_id"] == parent.profile.relay_id


def test_comment_push_description_is_lazy_for_the_recipient_language() -> None:
    owner = UserFactory()
    target = CommentFactory(user=owner, profile=ProfileFactory())
    comment = CommentFactory(target=target, body="hola", profile=ProfileFactory())

    kwargs = _sent_kwargs(send_comment_created_notification, comment.pk, owner.pk)

    assert isinstance(kwargs["push_description"], Promise)
    with override("es"):
        assert str(kwargs["push_description"]) == 'Comentó: "hola"'


def test_reply_push_description_is_lazy_for_the_recipient_language() -> None:
    owner = UserFactory()
    target = CommentFactory()
    parent = CommentFactory(target=target, user=owner, profile=ProfileFactory())
    reply = CommentFactory(target=target, in_reply_to=parent, body="hola", profile=ProfileFactory())

    kwargs = _sent_kwargs(send_reply_created_notification, reply.pk)

    assert isinstance(kwargs["push_description"], Promise)
    with override("es"):
        assert str(kwargs["push_description"]) == 'Respondió: "hola"'

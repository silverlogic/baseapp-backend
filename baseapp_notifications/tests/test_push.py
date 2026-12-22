from types import SimpleNamespace

import pytest
from graphql_relay import from_global_id

from baseapp_notifications.push import (
    build_push_extra,
    get_android_channel_id,
    get_object_url_path,
    get_profile_relay_id,
    to_app_path,
    truncate_snippet,
)

from .factories import NotificationFactory


def test_to_app_path_strips_host() -> None:
    assert to_app_path("https://app.example.com/rooms/abc") == "/rooms/abc"
    assert to_app_path("https://app.example.com/posts?id=1") == "/posts?id=1"


def test_to_app_path_keeps_path() -> None:
    assert to_app_path("/posts/1") == "/posts/1"


def test_to_app_path_drops_empty_query() -> None:
    assert to_app_path("https://app.example.com/posts/1?") == "/posts/1"


@pytest.mark.parametrize("value", [None, "", "javascript:alert(1)", "chat", "https://x.com"])
def test_to_app_path_rejects_bad(value) -> None:
    assert to_app_path(value) is None


def test_build_push_extra_without_notification() -> None:
    extra = build_push_extra(
        notification=None,
        verb="CHATS.NEW_CHAT_MESSAGE",
        url="https://x.com/rooms/r",
        profile_id="p",
    )

    assert extra == {
        "notification_id": None,
        "verb": "CHATS.NEW_CHAT_MESSAGE",
        "url": "/rooms/r",
        "profile_id": "p",
    }


@pytest.mark.django_db
def test_build_push_extra_uses_global_id() -> None:
    notification = NotificationFactory()

    extra = build_push_extra(notification=notification, verb="event", url=None, profile_id=None)

    assert from_global_id(extra["notification_id"])[1] == str(notification.pk)
    assert from_global_id(extra["notification_id"])[0] == "Notification"


@pytest.mark.parametrize(
    "verb,channel",
    [
        ("CHATS.NEW_CHAT_MESSAGE", "chats"),
        ("COMMENTS.COMMENT_CREATED", "social"),
        ("REACTIONS.REACTION_CREATED", "social"),
        (None, "default"),
        ("X", "default"),
    ],
)
def test_android_channel_id_by_verb(verb, channel) -> None:
    assert get_android_channel_id(verb) == channel


def test_truncate_snippet() -> None:
    assert truncate_snippet(None) == ""
    assert truncate_snippet("a" * 100) == "a" * 100
    result = truncate_snippet("a" * 101)
    assert len(result) == 100
    assert result == "a" * 99 + "…"


def test_get_object_url_path_walks_targets() -> None:
    target = SimpleNamespace(url_path=SimpleNamespace(path="/posts/1"))
    comment = SimpleNamespace(url_path=None, target=target)
    assert get_object_url_path(comment) == "/posts/1"
    assert get_object_url_path(SimpleNamespace(url_path=SimpleNamespace(path="posts/2"))) == (
        "/posts/2"
    )
    assert get_object_url_path(SimpleNamespace()) is None


def test_get_object_url_path_respects_max_depth() -> None:
    leaf = SimpleNamespace(url_path=SimpleNamespace(path="/x"))
    chain = SimpleNamespace(target=SimpleNamespace(target=leaf))
    assert get_object_url_path(chain, max_depth=2) is None
    assert get_object_url_path(chain, max_depth=3) == "/x"


def test_get_profile_relay_id() -> None:
    assert get_profile_relay_id(SimpleNamespace(profile=SimpleNamespace(relay_id="p1"))) == "p1"
    assert get_profile_relay_id(SimpleNamespace(profile=None)) is None
    assert get_profile_relay_id(SimpleNamespace()) is None

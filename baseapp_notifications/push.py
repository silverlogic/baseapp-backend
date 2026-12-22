from typing import Any
from urllib.parse import urlsplit

from django.contrib.auth import get_user_model
from graphql_relay import to_global_id

CHATS_CHANNEL_ID = "chats"
SOCIAL_CHANNEL_ID = "social"
DEFAULT_CHANNEL_ID = "default"


def to_app_path(url: str | None) -> str | None:
    """Reduce ``url`` to an app path: ``/path`` plus ``?query`` when the query is non-empty.

    Returns ``None`` for an empty value, a non-http(s) scheme, or anything that is not a path.
    """
    if not url:
        return None
    parts = urlsplit(url)
    if parts.scheme not in ("", "http", "https"):
        return None
    path = parts.path
    if not path.startswith("/"):
        return None
    return f"{path}?{parts.query}" if parts.query else path


def build_push_extra(
    *, notification: Any, verb: str, url: str | None, profile_id: str | None
) -> dict[str, str | None]:
    """The data every push carries so the mobile app can navigate on tap."""
    # Imported here: the GraphQL layer imports the services at module level.
    from .graphql.object_types import NotificationNode

    return {
        "notification_id": (
            to_global_id(NotificationNode._meta.name, str(notification.pk))
            if notification is not None
            else None
        ),
        "verb": verb,
        "url": to_app_path(url),
        "profile_id": profile_id,
    }


def get_android_channel_id(verb: str | None) -> str:
    """Android notification channel for ``verb``, by its group prefix (``CHATS.``, ...)."""
    group = (verb or "").split(".", 1)[0]
    if group == "CHATS":
        return CHATS_CHANNEL_ID
    if group in ("COMMENTS", "REACTIONS"):
        return SOCIAL_CHANNEL_ID
    return DEFAULT_CHANNEL_ID


def get_sender_user_ids(sender: Any) -> set[int]:
    """User ids behind ``sender``: a user, or every user of a profile. Empty if unknown."""
    if sender is None:
        return set()
    if hasattr(sender, "get_all_users"):
        return set(sender.get_all_users().values_list("pk", flat=True))
    if isinstance(sender, get_user_model()):
        return {sender.pk}
    return set()


def get_object_url_path(obj: Any, max_depth: int = 5) -> str | None:
    """App path of ``obj``'s page, walking up ``obj.target`` (e.g. comment -> commented object)."""
    for _ in range(max_depth):
        if obj is None:
            return None
        url_path = getattr(obj, "url_path", None)
        path = getattr(url_path, "path", None) if url_path is not None else None
        if path:
            return path if path.startswith("/") else f"/{path}"
        obj = getattr(obj, "target", None)
    return None


def truncate_snippet(text: str | None, limit: int = 100) -> str:
    """``text`` cut to ``limit`` characters, ending in an ellipsis when it was longer."""
    if text is None:
        return ""
    if len(text) <= limit:
        return text
    return text[: limit - 1] + "…"


def get_profile_relay_id(obj: Any) -> str | None:
    """Relay id of ``obj.profile``, or ``None`` when it has none."""
    profile = getattr(obj, "profile", None)
    return getattr(profile, "relay_id", None) if profile is not None else None

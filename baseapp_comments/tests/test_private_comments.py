"""`is_comments_private` and the root target of a comment chain (see the README)."""

import pytest
import swapper
from django.contrib.auth.models import Permission

from baseapp.content_feed.tests.factories import ContentPostFactory
from baseapp_comments.permissions import (
    CommentsPermissionsBackend,
    get_root_target,
    is_comment_activity_public,
)
from baseapp_core.models import DocumentId
from baseapp_core.plugins import shared_services
from baseapp_core.tests.factories import UserFactory
from baseapp_pages.tests.factories import PageFactory

from .factories import CommentFactory
from .test_target_visibility import StaffOnlyPageCommentsBackend, staff_only_page_comments

Comment = swapper.load_model("baseapp_comments", "Comment")
Page = swapper.load_model("baseapp_pages", "Page")
app_label = Comment._meta.app_label

pytestmark = pytest.mark.django_db


COMMENT_RELATIONS_QUERY = """
    query CommentRelations($id: ID!) {
        comment(id: $id) {
            id
            body
            inReplyTo { id body }
            target { ... on Comment { id body } }
        }
    }
"""

COMMENT_DELETE_GRAPHQL = """
    mutation CommentDelete($input: CommentDeleteInput!) {
        commentDelete(input: $input) {
            deletedId
            target { ... on Comment { id body } }
        }
    }
"""


def _comment(client, comment) -> dict | None:
    content = client(COMMENT_RELATIONS_QUERY, variables={"id": comment.relay_id}).json()
    assert "errors" not in content, content
    return content["data"]["comment"]


def _thread_on_a_restricted_page(user) -> dict:
    """page <- root <- nested <- deep, a public reply to `deep` and the user's comment on it."""
    root = CommentFactory(target=PageFactory(), body="root")
    nested = CommentFactory(target=root, body="nested")
    deep = CommentFactory(target=nested, body="deep")
    return {
        "root": root,
        "nested": nested,
        "deep": deep,
        "public_reply": CommentFactory(target=ContentPostFactory(), in_reply_to=deep),
        "own_comment_on_deep": CommentFactory(target=deep, user=user),
    }


def _assert_nested_reply_is_hidden(django_user_client, graphql_user_client) -> None:
    thread = _thread_on_a_restricted_page(django_user_client.user)

    # node(id): every level of the chain is hidden, not only the comment on the page itself.
    assert _comment(graphql_user_client, thread["root"]) is None
    assert _comment(graphql_user_client, thread["nested"]) is None
    assert _comment(graphql_user_client, thread["deep"]) is None

    # inReplyTo: a reply on a public target to the nested reply doesn't expose it.
    reply = _comment(graphql_user_client, thread["public_reply"])
    assert reply["id"] == thread["public_reply"].relay_id
    assert reply["inReplyTo"] is None

    # target: the delete payload of the user's own comment on the nested reply doesn't expose it.
    content = graphql_user_client(
        COMMENT_DELETE_GRAPHQL, variables={"input": {"id": thread["own_comment_on_deep"].relay_id}}
    ).json()
    assert "errors" not in content, content
    assert content["data"]["commentDelete"]["deletedId"] == thread["own_comment_on_deep"].relay_id
    assert content["data"]["commentDelete"]["target"] is None


def test_default_backend_hides_a_nested_reply_on_a_private_target(
    private_pages, django_user_client, graphql_user_client
) -> None:
    _assert_nested_reply_is_hidden(django_user_client, graphql_user_client)


@staff_only_page_comments
def test_a_backend_subclass_checking_only_the_root_hides_a_nested_reply(
    django_user_client, graphql_user_client
) -> None:
    """The subclass only checks `isinstance(obj, Page)`: it never walks the chain itself."""
    _assert_nested_reply_is_hidden(django_user_client, graphql_user_client)


def test_moderators_read_a_nested_reply_on_a_private_target(
    private_pages, django_user_client, graphql_user_client
) -> None:
    django_user_client.user.user_permissions.add(
        Permission.objects.get(content_type__app_label=app_label, codename="view_all_comments")
    )
    thread = _thread_on_a_restricted_page(django_user_client.user)

    assert _comment(graphql_user_client, thread["deep"])["target"]["body"] == "nested"
    reply = _comment(graphql_user_client, thread["public_reply"])
    assert reply["inReplyTo"]["body"] == "deep"


def test_nested_replies_on_a_public_target_stay_visible(private_pages, graphql_user_client) -> None:
    root = CommentFactory(target=ContentPostFactory(), body="root")
    deep = CommentFactory(target=CommentFactory(target=root), body="deep")

    assert _comment(graphql_user_client, deep)["body"] == "deep"


def test_default_permissions_derive_from_is_comments_private(private_pages) -> None:
    user = UserFactory()
    page = PageFactory()
    post = ContentPostFactory()
    nested_on_page = CommentFactory(target=CommentFactory(target=page))
    nested_on_post = CommentFactory(target=CommentFactory(target=post))

    for target in [page, nested_on_page]:
        assert not user.has_perm(f"{app_label}.view_target_comments", target)
        assert not user.has_perm(f"{app_label}.publish_comment_activity", target)
    for target in [post, nested_on_post]:
        assert user.has_perm(f"{app_label}.view_target_comments", target)
        assert user.has_perm(f"{app_label}.publish_comment_activity", target)


def test_a_superuser_never_publishes_comment_activity_under_a_private_target(
    private_pages,
) -> None:
    """Django's superuser shortcut must not apply on the root target of a comment either."""
    superuser = UserFactory(is_superuser=True)
    page = PageFactory()
    post = ContentPostFactory()

    for target in [page, CommentFactory(target=CommentFactory(target=page))]:
        assert not is_comment_activity_public(superuser, target)
    for target in [post, CommentFactory(target=CommentFactory(target=post))]:
        assert is_comment_activity_public(superuser, target)


def test_is_comments_private_is_false_by_default() -> None:
    service = shared_services.get("commentable_metadata")

    assert service.is_comments_private(PageFactory()) is False


def test_get_root_target_walks_the_chain() -> None:
    page = PageFactory()
    nested = CommentFactory(target=CommentFactory(target=CommentFactory(target=page)))

    assert get_root_target(nested) == page
    assert get_root_target(page) == page
    assert get_root_target(None) is None


def test_get_root_target_stops_on_a_loop() -> None:
    first = CommentFactory(target=PageFactory())
    second = CommentFactory(target=first)
    # A loop can't be created through the API, but the walk must not spin on one. update()
    # skips the save signals, which keep the targets' comment counts.
    Comment.objects.filter(pk=first.pk).update(
        target_document=DocumentId.get_or_create_for_object(second)
    )
    first = Comment.objects.get(pk=first.pk)

    assert get_root_target(first) is None


def test_default_backend_cant_restrict_without_private_targets() -> None:
    assert CommentsPermissionsBackend().can_restrict_target_comments() is False


def test_default_backend_can_restrict_with_private_targets(private_pages) -> None:
    assert CommentsPermissionsBackend().can_restrict_target_comments() is True


def test_a_backend_subclass_overriding_has_perm_can_restrict() -> None:
    assert StaffOnlyPageCommentsBackend().can_restrict_target_comments() is True


def test_a_looped_chain_fails_closed(private_pages) -> None:
    first = CommentFactory(target=PageFactory())
    second = CommentFactory(target=first)
    Comment.objects.filter(pk=first.pk).update(
        target_document=DocumentId.get_or_create_for_object(second)
    )
    user = UserFactory()

    assert not user.has_perm(f"{app_label}.view_target_comments", second)
    assert not user.has_perm(f"{app_label}.view_comment", second)
    assert not user.has_perm(f"{app_label}.publish_comment_activity", second)


def test_a_comment_whose_target_is_gone_fails_closed(private_pages) -> None:
    """The target row is gone but its DocumentId is left, so the comment has no root target."""
    comment = CommentFactory(target=ContentPostFactory())
    DocumentId.objects.filter(pk=comment.target_document_id).update(object_id=999_999_999)
    comment = Comment.objects.get(pk=comment.pk)
    user = UserFactory()

    assert not user.has_perm(f"{app_label}.view_comment", comment)
    assert not user.has_perm(f"{app_label}.publish_comment_activity", comment)


def test_a_too_deep_chain_fails_closed(private_pages, monkeypatch) -> None:
    from baseapp_comments import permissions

    monkeypatch.setattr(permissions, "MAX_TARGET_CHAIN_DEPTH", 2)
    deep = CommentFactory(target=CommentFactory(target=CommentFactory(target=ContentPostFactory())))

    assert get_root_target(deep) is None
    assert not UserFactory().has_perm(f"{app_label}.view_comment", deep)


class OverridesAHelperOnly(CommentsPermissionsBackend):
    def _target_comments_perm(self, user_obj, perm, obj) -> bool:
        return False


def test_any_backend_subclass_can_restrict() -> None:
    """Not only one overriding `has_perm`: overriding a helper must not hit the fast path."""
    assert OverridesAHelperOnly().can_restrict_target_comments() is True


def test_a_service_without_the_hook_makes_nothing_private() -> None:
    from baseapp_comments import permissions

    class LegacyService:
        service_name = "commentable_metadata"

        def is_available(self) -> bool:
            return True

    original = shared_services.get("commentable_metadata")
    shared_services.register(LegacyService())
    try:
        assert permissions._is_comments_private(PageFactory()) is False
        assert permissions._can_comments_be_private() is False
    finally:
        shared_services.register(original)

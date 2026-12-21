"""Query counts of `inReplyTo` and `target` in comments lists.

Both fields return a comment without `node(id)`, so each row checks `view_comment` on it. With
the default backend and no private targets nothing can deny `view_target_comments`, so that
check must not load the comment's target.
"""

import pytest
import swapper
from django.conf import settings
from django.contrib.auth.models import Permission
from django.test import override_settings

from baseapp_comments.permissions import CommentsPermissionsBackend
from baseapp_core.testing import assert_max_queries, assert_queries_dont_grow
from baseapp_core.testing.queries import capture_database_queries
from baseapp_pages.tests.factories import PageFactory

from .factories import CommentFactory

Comment = swapper.load_model("baseapp_comments", "Comment")
app_label = Comment._meta.app_label

pytestmark = pytest.mark.django_db

COMMENT_LIST_WITH_RELATIONS_QUERY = """
    query CommentListWithRelations($id: ID!) {
        node(id: $id) {
            ... on Comment {
                comments(first: 100) {
                    edges {
                        node {
                            id
                            inReplyTo { body }
                            target { ... on Comment { body } }
                        }
                    }
                }
            }
        }
    }
"""

ALL_COMMENTS_WITH_RELATIONS_QUERY = """
    query AllCommentsWithRelations {
        allComments(first: 100) {
            edges {
                node {
                    id
                    inReplyTo { body }
                    target { ... on Comment { body } }
                }
            }
        }
    }
"""

# One parent comment's comments through node(id), with `inReplyTo` and `target` on each row. The
# Comment ContentType lookup counts too: `assert_max_queries` starts from a cold cache. A
# `view_comment` that loads the parent's target costs 4 more here.
# Update this number deliberately if you change the resolvers or the permission checks.
EXPECTED_COMMENT_LIST_WITH_RELATIONS_QUERY_COUNT = 15


class ViewCommentCostsNothingBackend(CommentsPermissionsBackend):
    """The floor: `view_comment` granted without looking at the comment."""

    def has_perm(self, user_obj, perm, obj=None) -> bool | None:
        if perm == f"{app_label}.view_comment":
            return True
        return super().has_perm(user_obj, perm, obj)


view_comment_costs_nothing = override_settings(
    AUTHENTICATION_BACKENDS=[
        (
            "baseapp_comments.tests.test_graphql_query_counts_comment_relations."
            "ViewCommentCostsNothingBackend"
            if backend == "baseapp_comments.permissions.CommentsPermissionsBackend"
            else backend
        )
        for backend in settings.AUTHENTICATION_BACKENDS
    ]
)


def _parent() -> Comment:
    return CommentFactory(target=PageFactory(), body="parent")


def _add_rows(parent: Comment, n: int) -> None:
    """Rows whose `inReplyTo` is the parent, and rows whose `target` is the parent."""
    CommentFactory.create_batch(n, target=parent.target, in_reply_to=parent)
    CommentFactory.create_batch(n, target=parent)


def _add_threads(n: int) -> None:
    """`n` parents on their own pages, each with a reply and a comment on it."""
    for _ in range(n):
        _add_rows(_parent(), 1)


def test_comment_list_relations_query_count(graphql_user_client) -> None:
    parent = _parent()
    _add_rows(parent, 3)
    relay_id = parent.relay_id  # resolve outside the capture

    with assert_max_queries(
        EXPECTED_COMMENT_LIST_WITH_RELATIONS_QUERY_COUNT,
        hint="view_comment loads the comment's target although nothing can deny it",
    ):
        response = graphql_user_client(
            COMMENT_LIST_WITH_RELATIONS_QUERY, variables={"id": relay_id}
        )

    content = response.json()
    assert "errors" not in content, content
    edges = content["data"]["node"]["comments"]["edges"]
    assert len(edges) == 6
    assert all(
        (edge["node"]["inReplyTo"] or edge["node"]["target"])["body"] == "parent" for edge in edges
    )


def test_comment_list_relations_dont_grow_with_rows(graphql_user_client) -> None:
    parent = _parent()

    assert_queries_dont_grow(
        run=lambda: graphql_user_client(
            COMMENT_LIST_WITH_RELATIONS_QUERY, variables={"id": parent.relay_id}
        ),
        add_items=lambda n: _add_rows(parent, n),
        hint="inReplyTo / target check view_comment once per row and it loads the target",
    )


def _all_comments_query_count(graphql_user_client, rows: int) -> int:
    with capture_database_queries() as queries:
        content = graphql_user_client(ALL_COMMENTS_WITH_RELATIONS_QUERY).json()
    assert "errors" not in content, content
    assert len(content["data"]["allComments"]["edges"]) == rows
    return queries.count


@pytest.fixture
def moderator(django_user_client) -> None:
    django_user_client.user.user_permissions.add(
        Permission.objects.get(content_type__app_label=app_label, codename="view_all_comments")
    )


def test_view_comment_adds_no_queries_per_row_with_the_default_backend(
    moderator, graphql_user_client
) -> None:
    """Rows replying to different parents, so each `view_comment` sees a different comment.

    `allComments` resolves each row's `inReplyTo` and `target` on its own (it has N+1s of its
    own), so compare with the floor, a backend whose `view_comment` costs nothing, on the same
    rows, rather than with fixed numbers.
    """
    for threads in [1, 5]:
        _add_threads(threads - Comment.objects.filter(in_reply_to__isnull=False).count())
        default_count = _all_comments_query_count(graphql_user_client, 3 * threads)
        with view_comment_costs_nothing:
            floor_count = _all_comments_query_count(graphql_user_client, 3 * threads)

        assert default_count == floor_count, f"{threads} threads"

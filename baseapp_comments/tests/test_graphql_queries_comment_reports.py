import pytest
from django.test import override_settings

from baseapp_core.testing import assert_queries_dont_grow
from baseapp_core.tests.factories import UserFactory
from baseapp_pages.tests.factories import PageFactory
from baseapp_profiles.tests.factories import ProfileFactory
from baseapp_reports.tests.factories import ReportFactory

from .factories import CommentFactory

pytestmark = pytest.mark.django_db

COMMENT_REPORTS_QUERY = """
    query GetObject($id: ID!) {
        node(id: $id) {
            ... on CommentsInterface {
                comments {
                    edges {
                        node {
                            id
                            canReport: hasPerm(perm: "report")
                            reportsCount
                        }
                    }
                }
            }
        }
    }
"""


def _comments_by_id(content) -> dict:
    edges = content["data"]["node"]["comments"]["edges"]
    return {edge["node"]["id"]: edge["node"] for edge in edges}


def test_user_can_report_other_users_comments_only(django_user_client, graphql_user_client) -> None:
    page = PageFactory()
    own_comment = CommentFactory(target=page, user=django_user_client.user)
    other_comment = CommentFactory(target=page, user=UserFactory())

    response = graphql_user_client(COMMENT_REPORTS_QUERY, variables={"id": page.relay_id})
    comments = _comments_by_id(response.json())

    assert comments[own_comment.relay_id]["canReport"] is False
    assert comments[other_comment.relay_id]["canReport"] is True


def test_user_cant_report_comment_posted_as_current_profile(
    django_user_client, graphql_user_client
) -> None:
    page = PageFactory()
    profile = ProfileFactory(owner=django_user_client.user)
    comment = CommentFactory(target=page, user=UserFactory(), profile=profile)

    response = graphql_user_client(
        COMMENT_REPORTS_QUERY,
        variables={"id": page.relay_id},
        headers={"HTTP_CURRENT_PROFILE": profile.relay_id},
    )
    comments = _comments_by_id(response.json())

    assert comments[comment.relay_id]["canReport"] is False


def test_anon_cant_report_comments(graphql_client) -> None:
    page = PageFactory()
    comment = CommentFactory(target=page)

    response = graphql_client(COMMENT_REPORTS_QUERY, variables={"id": page.relay_id})
    comments = _comments_by_id(response.json())

    assert comments[comment.relay_id]["canReport"] is False


@override_settings(ENABLE_PUBLIC_ID_LOGIC=True)
def test_reports_count_on_comments_does_not_n_plus_one(graphql_user_client) -> None:
    page = PageFactory()
    reported_comment = CommentFactory(target=page)
    ReportFactory.create_batch(2, target=reported_comment)
    relay_id = page.relay_id

    response = graphql_user_client(COMMENT_REPORTS_QUERY, variables={"id": relay_id})
    comments = _comments_by_id(response.json())
    assert comments[reported_comment.relay_id]["reportsCount"]["total"] == 2

    assert_queries_dont_grow(
        run=lambda: graphql_user_client(COMMENT_REPORTS_QUERY, variables={"id": relay_id}),
        add_items=lambda n: CommentFactory.create_batch(n, target=page),
        small=1,
        big=6,
        hint="BaseCommentObjectType.pre_optimization_hook lost the reportable_metadata annotation",
    )

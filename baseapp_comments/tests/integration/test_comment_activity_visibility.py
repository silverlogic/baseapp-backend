import pytest
import swapper
from django.conf import settings
from django.contrib.auth.models import Permission
from django.test import override_settings

from baseapp.activity_log.models import ActivityLog, VisibilityTypes
from baseapp.content_feed.tests.factories import ContentPostFactory
from baseapp_comments.permissions import CommentsPermissionsBackend
from baseapp_pages.tests.factories import PageFactory

from ..factories import CommentFactory

pytestmark = [pytest.mark.django_db, pytest.mark.celery_app]

Comment = swapper.load_model("baseapp_comments", "Comment")
Page = swapper.load_model("baseapp_pages", "Page")
app_label = Comment._meta.app_label


class PrivatePageCommentActivityBackend(CommentsPermissionsBackend):
    """Comment activity on pages stays private; every other target keeps the defaults."""

    def has_perm(self, user_obj, perm, obj=None) -> bool | None:
        if perm == f"{app_label}.publish_comment_activity" and isinstance(obj, Page):
            return False
        return super().has_perm(user_obj, perm, obj)


private_page_comment_activity = override_settings(
    AUTHENTICATION_BACKENDS=[
        (
            "baseapp_comments.tests.integration.test_comment_activity_visibility."
            "PrivatePageCommentActivityBackend"
            if backend == "baseapp_comments.permissions.CommentsPermissionsBackend"
            else backend
        )
        for backend in settings.AUTHENTICATION_BACKENDS
    ]
)

COMMENT_CREATE_GRAPHQL = """
    mutation CommentCreate($input: CommentCreateInput!) {
        commentCreate(input: $input) {
            comment { node { id } }
        }
    }
"""

COMMENT_UPDATE_GRAPHQL = """
    mutation CommentUpdate($input: CommentUpdateInput!) {
        commentUpdate(input: $input) {
            comment { id }
        }
    }
"""

COMMENT_PIN_GRAPHQL = """
    mutation CommentPin($input: CommentPinInput!) {
        commentPin(input: $input) {
            comment { id }
        }
    }
"""

ACTIVITY_LOGS_GRAPHQL = """
    query ActivityLogs {
        activityLogs {
            edges { node { verb } }
        }
    }
"""


def _public_verbs() -> list[str]:
    return list(
        ActivityLog.objects.filter(visibility=VisibilityTypes.PUBLIC).values_list("verb", flat=True)
    )


def test_comment_activity_is_public_by_default(graphql_user_client, celery_config) -> None:
    page = PageFactory()

    graphql_user_client(
        COMMENT_CREATE_GRAPHQL,
        variables={"input": {"targetObjectId": page.relay_id, "body": "my comment"}},
    )

    assert _public_verbs() == [f"{app_label}.add_comment"]


@private_page_comment_activity
def test_comment_create_activity_stays_private_when_denied(
    graphql_user_client, graphql_client, celery_config
) -> None:
    page = PageFactory()

    graphql_user_client(
        COMMENT_CREATE_GRAPHQL,
        variables={"input": {"targetObjectId": page.relay_id, "body": "internal note"}},
    )

    assert Comment.objects.filter(body="internal note").exists()
    assert _public_verbs() == []
    content = graphql_client(ACTIVITY_LOGS_GRAPHQL).json()
    assert content["data"]["activityLogs"]["edges"] == []


@private_page_comment_activity
def test_comment_activity_on_other_targets_stays_public(graphql_user_client, celery_config) -> None:
    # A comment on a page would resolve to the page, its root target.
    target = CommentFactory(target=ContentPostFactory())

    graphql_user_client(
        COMMENT_CREATE_GRAPHQL,
        variables={"input": {"targetObjectId": target.relay_id, "body": "my comment"}},
    )

    assert _public_verbs() == [f"{app_label}.add_comment"]


@private_page_comment_activity
def test_comment_update_activity_stays_private_when_denied(
    django_user_client, graphql_user_client, celery_config
) -> None:
    comment = CommentFactory(target=PageFactory(), user=django_user_client.user)

    graphql_user_client(
        COMMENT_UPDATE_GRAPHQL,
        variables={"input": {"id": comment.relay_id, "body": "edited note"}},
    )

    comment.refresh_from_db()
    assert comment.body == "edited note"
    assert _public_verbs() == []


@private_page_comment_activity
def test_comment_pin_activity_stays_private_when_denied(
    django_user_client, graphql_user_client, celery_config
) -> None:
    perm = Permission.objects.get(content_type__app_label=app_label, codename="pin_comment")
    django_user_client.user.user_permissions.add(perm)
    comment = CommentFactory(target=PageFactory())

    graphql_user_client(COMMENT_PIN_GRAPHQL, variables={"input": {"id": comment.relay_id}})

    comment.refresh_from_db()
    assert comment.is_pinned is True
    assert _public_verbs() == []


def test_refused_comment_create_sets_no_public_activity(graphql_user_client, celery_config) -> None:
    target = CommentFactory(is_comments_enabled=False)

    content = graphql_user_client(
        COMMENT_CREATE_GRAPHQL,
        variables={"input": {"targetObjectId": target.relay_id, "body": "refused"}},
    ).json()

    assert content["errors"][0]["extensions"]["code"] == "permission_required"
    assert _public_verbs() == []


TWO_COMMENTS_GRAPHQL = """
    mutation TwoComments($first: CommentCreateInput!, $second: CommentCreateInput!) {
        first: commentCreate(input: $first) { comment { node { id } } }
        second: commentCreate(input: $second) { comment { node { id } } }
    }
"""


@private_page_comment_activity
@pytest.mark.parametrize("private_first", [True, False])
def test_a_private_comment_keeps_the_whole_request_private(
    graphql_user_client, celery_config, private_first
) -> None:
    """The activity log has one entry per request, shared by both mutations."""
    private_input = {"targetObjectId": PageFactory().relay_id, "body": "internal note"}
    public_input = {
        "targetObjectId": CommentFactory(target=ContentPostFactory()).relay_id,
        "body": "public comment",
    }
    first, second = (
        (private_input, public_input) if private_first else (public_input, private_input)
    )

    content = graphql_user_client(
        TWO_COMMENTS_GRAPHQL, variables={"first": first, "second": second}
    ).json()

    assert "errors" not in content, content
    assert Comment.objects.filter(body__in=["internal note", "public comment"]).count() == 2
    assert _public_verbs() == []


ACTIVITY_LOGS_WITH_EVENTS_GRAPHQL = """
    query ActivityLogsWithEvents {
        activityLogs {
            edges {
                node {
                    verb
                    events {
                        edges { node { diff obj { ... on Comment { body } } } }
                    }
                }
            }
        }
    }
"""


@pytest.mark.parametrize("on_a_nested_reply", [False, True])
def test_a_private_target_keeps_the_comment_body_out_of_activity_logs(
    private_pages, django_user_client, graphql_user_client, graphql_client, on_a_nested_reply
) -> None:
    page = PageFactory()
    target = page
    if on_a_nested_reply:
        # Only a moderator may read, so reply to, a nested reply on a private target.
        django_user_client.user.user_permissions.add(
            Permission.objects.get(content_type__app_label=app_label, codename="view_all_comments")
        )
        target = CommentFactory(target=CommentFactory(target=page))

    created = graphql_user_client(
        COMMENT_CREATE_GRAPHQL,
        variables={"input": {"targetObjectId": target.relay_id, "body": "internal note"}},
    ).json()
    assert "errors" not in created, created
    comment = Comment.objects.get(body="internal note")
    updated = graphql_user_client(
        COMMENT_UPDATE_GRAPHQL,
        variables={"input": {"id": comment.relay_id, "body": "edited internal note"}},
    ).json()
    assert "errors" not in updated, updated

    assert _public_verbs() == []
    for client in [graphql_client, graphql_user_client]:
        content = client(ACTIVITY_LOGS_WITH_EVENTS_GRAPHQL).json()
        assert "errors" not in content, content
        # No log entry, so neither the diff nor NodeLogEvent.obj can carry the body.
        assert content["data"]["activityLogs"]["edges"] == []
        assert "internal note" not in str(content)


def test_a_public_target_shows_the_comment_body_in_activity_logs(
    private_pages, graphql_user_client, graphql_client
) -> None:
    """The control for the test above: the same query does expose a public comment's body."""
    graphql_user_client(
        COMMENT_CREATE_GRAPHQL,
        variables={
            "input": {"targetObjectId": ContentPostFactory().relay_id, "body": "public note"}
        },
    )

    content = graphql_client(ACTIVITY_LOGS_WITH_EVENTS_GRAPHQL).json()

    assert "errors" not in content, content
    assert [e["node"]["verb"] for e in content["data"]["activityLogs"]["edges"]] == [
        f"{app_label}.add_comment"
    ]
    assert "public note" in str(content)


@pytest.mark.parametrize("on_a_nested_reply", [False, True])
def test_a_superusers_note_on_a_private_target_stays_out_of_activity_logs(
    private_pages, django_user_client, graphql_user_client, graphql_client, on_a_nested_reply
) -> None:
    """Django's `has_perm` grants a superuser everything; publishing must not go through it,
    neither for the target itself nor for the root target of a comment on a comment.
    """
    django_user_client.user.is_superuser = True
    django_user_client.user.save()
    target = PageFactory()
    if on_a_nested_reply:
        target = CommentFactory(target=CommentFactory(target=target))

    created = graphql_user_client(
        COMMENT_CREATE_GRAPHQL,
        variables={"input": {"targetObjectId": target.relay_id, "body": "staff note"}},
    ).json()

    assert "errors" not in created, created
    assert Comment.objects.filter(body="staff note").exists()
    assert _public_verbs() == []
    content = graphql_client(ACTIVITY_LOGS_WITH_EVENTS_GRAPHQL).json()
    assert "errors" not in content, content
    # No log entry, so neither the diff nor NodeLogEvent.obj can carry the body.
    assert content["data"]["activityLogs"]["edges"] == []
    assert "staff note" not in str(content)

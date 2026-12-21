from collections.abc import Generator

import pytest
import swapper
from django.contrib.auth.models import Permission

from baseapp_comments.tests.factories import CommentFactory
from baseapp_comments.tests.helpers import PrivatePagesMetadataService
from baseapp_core.plugins import shared_services
from baseapp_core.tests.factories import UserFactory
from baseapp_pages.tests.factories import PageFactory
from baseapp_profiles.tests.factories import ProfileFactory

from .factories import ReportFactory, ReportTypeFactory

Comment = swapper.load_model("baseapp_comments", "Comment")
Report = swapper.load_model("baseapp_reports", "Report")
ReportType = swapper.load_model("baseapp_reports", "ReportType")

pytestmark = pytest.mark.django_db

REPORT_CREATE_GRAPHQL = """
mutation ReportCreate($input: ReportCreateInput!) {
    reportCreate(input: $input) {
        report {
            node {
                id
                target {
                    id
                }
            }
        }
        target {
            ... on Node {
                id
            }
            reportsCount
            myReport {
                id
            }
        }
    }
}
"""

REPORT_TYPES_GRAPHQL = """
query ReportTypes($targetObjectId: String) {
    allReportTypes(topLevelOnly: true, targetObjectId: $targetObjectId) {
        edges {
            node {
                key
            }
        }
    }
}
"""

REPORT_TARGET_GRAPHQL = """
query ReportTarget($id: ID!) {
    report(id: $id) {
        id
        target {
            id
            ... on Comment {
                body
            }
        }
    }
}
"""


@pytest.fixture
def private_pages() -> Generator[None, None, None]:
    """Every page's comments are private (`is_comments_private`), with the default backend."""
    original = shared_services.get("commentable_metadata")
    shared_services.register(PrivatePagesMetadataService())
    yield
    shared_services.register(original)


def _grant(user, app_label: str, codename: str) -> None:
    user.user_permissions.add(
        Permission.objects.get(content_type__app_label=app_label, codename=codename)
    )


def _report_target(client, report) -> dict | None:
    content = client(REPORT_TARGET_GRAPHQL, variables={"id": report.relay_id}).json()
    assert "errors" not in content, content
    assert content["data"]["report"]["id"] == report.relay_id
    return content["data"]["report"]["target"]


def _report_variables(comment, report_type) -> dict:
    return {
        "input": {
            "targetObjectId": comment.relay_id,
            "reportTypeId": report_type.relay_id,
            "reportSubject": "spam",
        }
    }


def test_user_can_report_someone_elses_comment(django_user_client, graphql_user_client) -> None:
    comment = CommentFactory(user=UserFactory())
    # Seeded by the reports migration (`seed_default_report_types`) for comments.
    report_type = ReportType.objects.get(key="spam")

    response = graphql_user_client(
        REPORT_CREATE_GRAPHQL, variables=_report_variables(comment, report_type)
    )
    content = response.json()

    assert "errors" not in content
    payload = content["data"]["reportCreate"]
    assert payload["report"]["node"]["target"]["id"] == comment.relay_id
    assert payload["target"]["id"] == comment.relay_id
    assert payload["target"]["reportsCount"]["total"] == 1
    assert payload["target"]["reportsCount"]["spam"] == 1
    assert payload["target"]["myReport"]["id"] == payload["report"]["node"]["id"]

    report = Report.objects.get()
    assert report.user == django_user_client.user
    assert report.target == comment


def test_user_cant_report_own_comment(django_user_client, graphql_user_client) -> None:
    comment = CommentFactory(user=django_user_client.user)
    report_type = ReportTypeFactory(set_content_types=comment)

    response = graphql_user_client(
        REPORT_CREATE_GRAPHQL, variables=_report_variables(comment, report_type)
    )
    content = response.json()

    assert content["errors"][0]["message"] == "You cannot report yourself"
    assert content["errors"][0]["extensions"]["code"] == "invalid_action"
    assert Report.objects.count() == 0


def test_user_cant_report_comment_posted_as_current_profile(
    django_user_client, graphql_user_client
) -> None:
    profile = ProfileFactory(owner=django_user_client.user)
    comment = CommentFactory(user=UserFactory(), profile=profile)
    report_type = ReportTypeFactory(set_content_types=comment)

    response = graphql_user_client(
        REPORT_CREATE_GRAPHQL,
        variables=_report_variables(comment, report_type),
        headers={"HTTP_CURRENT_PROFILE": profile.relay_id},
    )
    content = response.json()

    assert content["errors"][0]["message"] == "You cannot report yourself"
    assert Report.objects.count() == 0


def test_anon_cant_report_comment(graphql_client) -> None:
    comment = CommentFactory()
    report_type = ReportTypeFactory(set_content_types=comment)

    response = graphql_client(
        REPORT_CREATE_GRAPHQL, variables=_report_variables(comment, report_type)
    )
    content = response.json()

    assert content["errors"][0]["message"] == "authentication required"
    assert Report.objects.count() == 0


def test_seeded_report_types_are_scoped_to_comments(graphql_user_client) -> None:
    comment = CommentFactory(user=UserFactory())

    response = graphql_user_client(
        REPORT_TYPES_GRAPHQL, variables={"targetObjectId": comment.relay_id}
    )
    content = response.json()

    keys = {edge["node"]["key"] for edge in content["data"]["allReportTypes"]["edges"]}
    assert keys == {"spam", "inappropriate", "fake", "other"}


def test_report_target_returns_a_comment_the_user_may_view(
    django_user_client, graphql_user_client
) -> None:
    comment = CommentFactory(target=PageFactory(), user=UserFactory(), body="visible")
    report = ReportFactory(user=django_user_client.user, target=comment)

    target = _report_target(graphql_user_client, report)

    assert target == {"id": comment.relay_id, "body": "visible"}


def test_report_target_hides_a_comment_whose_target_went_private_from_its_reporter(
    django_user_client, graphql_user_client
) -> None:
    comment = CommentFactory(target=PageFactory(), user=UserFactory(), body="secret")
    report_type = ReportType.objects.get(key="spam")
    content = graphql_user_client(
        REPORT_CREATE_GRAPHQL, variables=_report_variables(comment, report_type)
    ).json()
    assert "errors" not in content, content
    report = Report.objects.get()

    # The page's comments go private after the report: the reporter keeps the report, not the body.
    original = shared_services.get("commentable_metadata")
    shared_services.register(PrivatePagesMetadataService())
    try:
        assert _report_target(graphql_user_client, report) is None
    finally:
        shared_services.register(original)


def test_report_target_hides_a_private_comment_from_a_report_viewer(
    private_pages, django_user_client, graphql_user_client
) -> None:
    """`view_report` lets the user read every report, but not the comments they point at."""
    _grant(django_user_client.user, Report._meta.app_label, "view_report")
    comment = CommentFactory(target=PageFactory(), user=UserFactory(), body="secret")
    report = ReportFactory(user=UserFactory(), target=comment)

    assert _report_target(graphql_user_client, report) is None


def test_report_target_shows_a_private_comment_to_a_moderator(
    private_pages, django_user_client, graphql_user_client
) -> None:
    _grant(django_user_client.user, Report._meta.app_label, "view_report")
    _grant(django_user_client.user, Comment._meta.app_label, "view_all_comments")
    comment = CommentFactory(target=PageFactory(), user=UserFactory(), body="secret")
    report = ReportFactory(user=UserFactory(), target=comment)

    assert _report_target(graphql_user_client, report) == {
        "id": comment.relay_id,
        "body": "secret",
    }


def test_report_target_returns_a_profile_unchanged(
    private_pages, django_user_client, graphql_user_client
) -> None:
    profile = ProfileFactory()
    report = ReportFactory(user=django_user_client.user, target=profile)

    assert _report_target(graphql_user_client, report) == {"id": profile.relay_id}

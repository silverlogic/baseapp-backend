import pytest
import swapper

from baseapp_comments.tests.factories import CommentFactory
from baseapp_core.tests.factories import UserFactory
from baseapp_profiles.tests.factories import ProfileFactory

from .factories import ReportTypeFactory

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

import pytest
import swapper

from baseapp_core.plugins import shared_services
from baseapp_profiles.tests.factories import ProfileFactory

from .factories import ReportTypeFactory

Report = swapper.load_model("baseapp_reports", "Report")

pytestmark = pytest.mark.django_db

REPORT_CREATE_GRAPHQL = """
mutation ReportCreate($input: ReportCreateInput!) {
    reportCreate(input: $input) {
        report {
            node {
                id
                created
            }
        }
    }
}
"""


def test_anon_cant_report(graphql_client) -> None:
    other_profile = ProfileFactory()
    report_type = ReportTypeFactory()

    variables = {
        "input": {
            "targetObjectId": other_profile.relay_id,
            "reportTypeId": report_type.relay_id,
            "reportSubject": "test",
        }
    }

    response = graphql_client(REPORT_CREATE_GRAPHQL, variables=variables)

    content = response.json()
    assert content["errors"][0]["message"] == "authentication required"
    assert Report.objects.count() == 0


def test_user_can_report(django_user_client, graphql_user_client) -> None:
    other_profile = ProfileFactory()
    report_type = ReportTypeFactory()

    variables = {
        "input": {
            "targetObjectId": other_profile.relay_id,
            "reportTypeId": report_type.relay_id,
            "reportSubject": "test",
        }
    }

    response = graphql_user_client(REPORT_CREATE_GRAPHQL, variables=variables)
    content = response.json()
    assert content["data"]["reportCreate"]["report"]["node"]["created"]
    assert Report.objects.count() == 1

    other_profile.refresh_from_db()
    metadata_service = shared_services.get("reportable_metadata")
    assert metadata_service.get_reports_count(other_profile)["total"] == 1


REPORT_CREATE_WITH_TARGET_GRAPHQL = """
mutation ReportCreate($input: ReportCreateInput!) {
    reportCreate(input: $input) {
        report {
            node {
                id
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


def test_report_create_payload_reflects_the_new_report_on_a_profile(
    django_user_client, graphql_user_client
) -> None:
    """The profile comes through get_node, whose queryset annotates the counts before the report."""
    other_profile = ProfileFactory()
    report_type = ReportTypeFactory(set_content_types=other_profile)

    response = graphql_user_client(
        REPORT_CREATE_WITH_TARGET_GRAPHQL,
        variables={
            "input": {
                "targetObjectId": other_profile.relay_id,
                "reportTypeId": report_type.relay_id,
                "reportSubject": "test",
            }
        },
    )
    content = response.json()

    assert "errors" not in content, content
    payload = content["data"]["reportCreate"]
    assert payload["target"]["id"] == other_profile.relay_id
    assert payload["target"]["reportsCount"]["total"] == 1
    assert payload["target"]["reportsCount"][report_type.key] == 1
    assert payload["target"]["myReport"]["id"] == payload["report"]["node"]["id"]


def test_user_profile_cant_self_report(django_user_client, graphql_user_client) -> None:
    profile = django_user_client.user.profile
    report_type = ReportTypeFactory()

    variables = {
        "input": {
            "targetObjectId": profile.relay_id,
            "reportTypeId": report_type.relay_id,
            "reportSubject": "test",
        }
    }

    response = graphql_user_client(REPORT_CREATE_GRAPHQL, variables=variables)
    content = response.json()

    assert Report.objects.count() == 0

    profile.refresh_from_db()
    metadata_service = shared_services.get("reportable_metadata")
    assert metadata_service.get_reports_count(profile)["total"] == 0

    assert content["errors"][0]["message"] == "You cannot report yourself"

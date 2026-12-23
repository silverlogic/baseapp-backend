import logging

import pytest
from django.http import HttpResponse

from baseapp_core.tests.fixtures import DjangoClient

pytestmark = pytest.mark.django_db

INVALID_JSON = "POST body sent invalid JSON."


def _error_messages(response: HttpResponse) -> list[str]:
    return [error["message"] for error in response.json()["errors"]]


def test_deeply_nested_json_body_is_a_bad_request(
    django_client: DjangoClient, caplog: pytest.LogCaptureFixture
) -> None:
    """Regression for BASEAPP-BACKEND-TEMPLATE-GT.

    JSON nested deeper than Python's recursion limit makes `json.loads` raise `RecursionError`,
    which graphene-django does not catch: the view crashed with a 500 and a Sentry error. It is
    a malformed request, so it must get the same 400 as any other invalid JSON body.
    """
    depth = 100_000
    body = "[" * depth + "]" * depth

    with caplog.at_level(logging.DEBUG):
        response = django_client.post("/graphql", data=body, content_type="application/json")

    assert response.status_code == 400
    assert _error_messages(response) == [INVALID_JSON]
    assert [record for record in caplog.records if record.levelno >= logging.ERROR] == []


@pytest.mark.parametrize(
    "fields",
    [
        {"operations": "{not json", "map": "{}"},
        {"operations": '{"query": "query { __typename }"}', "map": "{not json"},
        {"operations": "[" * 100_000 + "]" * 100_000, "map": "{}"},
    ],
    ids=["invalid-operations", "invalid-map", "deeply-nested-operations"],
)
def test_undecodable_multipart_operations_are_a_bad_request(
    django_client: DjangoClient, fields: dict[str, str]
) -> None:
    response = django_client.post("/graphql", data=fields)

    assert response.status_code == 400
    assert _error_messages(response) == [INVALID_JSON]


def test_invalid_json_body_is_still_a_bad_request(django_client: DjangoClient) -> None:
    response = django_client.post("/graphql", data="{not json", content_type="application/json")

    assert response.status_code == 400
    assert _error_messages(response) == [INVALID_JSON]


def test_valid_bodies_still_execute(django_client: DjangoClient) -> None:
    json_response = django_client.post(
        "/graphql", data={"query": "query { __typename }"}, content_type="application/json"
    )
    multipart_response = django_client.post(
        "/graphql", data={"operations": '{"query": "query { __typename }"}', "map": "{}"}
    )

    assert json_response.status_code == 200
    assert json_response.json() == {"data": {"__typename": "Query"}}
    assert multipart_response.status_code == 200
    assert multipart_response.json() == {"data": {"__typename": "Query"}}

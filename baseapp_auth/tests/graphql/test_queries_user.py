import logging
from unittest import mock

import pytest
from django.contrib.auth.models import Permission
from django.db import connections
from django.test import override_settings
from graphene_django.debug import DjangoDebugMiddleware
from graphene_django.debug.sql.tracking import unwrap_cursor
from graphene_django.settings import graphene_settings

from baseapp_core.testing import assert_max_queries
from baseapp_core.tests.factories import UserFactory

pytestmark = pytest.mark.django_db

QUERY = """
    query GetUser($id: ID!) {
        user(id: $id) {
            id
            pk
            isAuthenticated
            email
        }
    }
"""

MALICIOUS_QUERY = """
    query MaliciousLoop {
        users {
            edges {
                node {
                    comments {
                        edges {
                            node {
                                user {
                                    comments {
                                        edges {
                                            node {
                                                user {
                                                    comments {
                                                        edges {
                                                            node {
                                                                id
                                                            }
                                                        }
                                                    }
                                                }
                                            }
                                        }
                                    }
                                }
                            }
                        }
                    }
                }
            }
        }
    }
"""

QUERY_USERS_LIST = """
    query GetUsersList {
        users {
            edges {
                node {
                    id
                    firstName
                    lastName
                    profile {
                        id
                        name
                    }
                }
            }
        }
    }
"""

QUERY_USERS_LIST_WITH_FILTERS = """
    query GetUsersList($q: String) {
        users(q: $q) {
            edges {
                node {
                    id
                    fullName
                    email
                    isActive
                }
            }
        }
    }
"""


def test_anon_cannot_query_user_by_pk(graphql_client) -> None:
    user = UserFactory()
    response = graphql_client(QUERY, variables={"id": user.pk})
    content = response.json()

    assert content["errors"][0]["message"] == "User is not compatible with the PK strategy"


def test_user_can_query_user_by_relay_id(django_user_client, graphql_user_client) -> None:
    user = UserFactory()
    response = graphql_user_client(QUERY, variables={"id": user.relay_id})
    content = response.json()

    assert content["data"]["user"]["id"] == user.relay_id
    assert content["data"]["user"]["isAuthenticated"] is False


def test_user_cant_view_others_private_field(django_user_client, graphql_user_client) -> None:
    user = UserFactory()
    response = graphql_user_client(QUERY, variables={"id": user.relay_id})
    content = response.json()

    assert content["data"]["user"]["email"] is None


def test_staff_can_view_others_private_field(django_user_client, graphql_user_client) -> None:
    django_user_client.user.is_staff = True
    django_user_client.user.save()

    user = UserFactory()
    response = graphql_user_client(QUERY, variables={"id": user.relay_id})
    content = response.json()

    assert content["data"]["user"]["email"] == user.email


def test_superuser_can_view_others_private_field(django_user_client, graphql_user_client) -> None:
    django_user_client.user.is_superuser = True
    django_user_client.user.save()

    user = UserFactory()
    response = graphql_user_client(QUERY, variables={"id": user.relay_id})
    content = response.json()

    assert content["data"]["user"]["email"] == user.email


def test_user_with_perm_can_view_others_private_field(
    django_user_client, graphql_user_client
) -> None:
    user = UserFactory()

    perm = Permission.objects.get(
        content_type__app_label=user._meta.app_label, codename="view_user_email"
    )
    django_user_client.user.user_permissions.add(perm)

    response = graphql_user_client(QUERY, variables={"id": user.relay_id})
    content = response.json()

    assert content["data"]["user"]["email"] == user.email


def test_overcomplex_queries_are_not_executed(graphql_client) -> None:
    with assert_max_queries(0):
        response = graphql_client(MALICIOUS_QUERY)
    content = response.json()

    assert content["errors"][0]["message"] == "Query complexity exceeds the maximum allowed of 3"


@override_settings(ENABLE_PUBLIC_ID_LOGIC=False)
def test_anon_can_query_users_list_with_optimized_query(graphql_client) -> None:
    UserFactory.create_batch(10)
    with assert_max_queries(5):
        response = graphql_client(QUERY_USERS_LIST)
    content = response.json()

    assert len(content["data"]["users"]["edges"]) == 10

    # With optimizer queries are expected to be 5:
    # 1. ContentType lookup for users.user (cold-cache; fired by
    #    AbstractUserObjectType.pre_optimization_hook to embed the User ct_id in
    #    inline RatableMetadata Subqueries on the user SELECT).
    # 2. ContentType lookup for profiles.profile (cold-cache; the user SELECT joins
    #    profiles_profile via profile_id, so the optimizer walks into
    #    ProfileObjectType.pre_optimization_hook which fires its own annotate_queryset
    #    calls for the profile half).
    # 3. SELECT users_user with _ratable_* Subqueries inlined for RatingsInterface +
    #    LEFT JOIN profiles_profile.
    # 4. SELECT COUNT(*) for pagination.
    # 5. Same as #3 with LIMIT 10 for the returned page slice.


@override_settings(ENABLE_PUBLIC_ID_LOGIC=True)
def test_anon_can_query_users_list_with_optimized_query_with_public_id(
    graphql_client,
) -> None:
    UserFactory.create_batch(10)
    with assert_max_queries(7):
        response = graphql_client(QUERY_USERS_LIST)
    content = response.json()

    assert len(content["data"]["users"]["edges"]) == 10

    # With optimizer queries are expected to be 7:
    # 1. ContentType lookup for users.user (cold-cache; cached after first request in production)
    # 2. ContentType lookup for profiles.profile (cold-cache; same caching as above)
    # 3. SELECT users_user with _ratable_* Subqueries inlined by
    #    AbstractUserObjectType.pre_optimization_hook (RatableMetadataService.annotate_queryset)
    # 4. SELECT profiles_profile with _commentable_*, _followable_*, mapped_public_id Subqueries
    #    inlined by ProfileObjectType.pre_optimization_hook
    # 5. SELECT COUNT(*) for pagination
    # 6. Same as #3 with LIMIT 10 for the returned page slice
    # 7. Same as #4 for the page's profiles


def test_anon_can_query_users_list_with_filter_by_email(graphql_client) -> None:
    UserFactory.create_batch(2)
    UserFactory(email="test@test.com")
    response = graphql_client(QUERY_USERS_LIST_WITH_FILTERS, variables={"q": "test@test.com"})
    content = response.json()

    assert len(content["data"]["users"]["edges"]) == 1


def test_anon_can_query_users_list_with_filter_by_profile_name(graphql_client) -> None:
    UserFactory.create_batch(2)
    user_1 = UserFactory()
    user_1.profile.name = "test"
    user_1.profile.save()
    user_2 = UserFactory()
    user_2.profile.name = "testing"
    user_2.profile.save()
    response = graphql_client(QUERY_USERS_LIST_WITH_FILTERS, variables={"q": "test"})
    content = response.json()

    assert len(content["data"]["users"]["edges"]) == 2


def test_invalid_order_by_is_a_client_error_not_a_logged_exception(
    django_user_client, graphql_user_client, caplog: pytest.LogCaptureFixture
) -> None:
    """Regression for BASEAPP-BACKEND-TEMPLATE-GV.

    `UsersFilter` rejects an unknown `orderBy` choice. The client must still get the validation
    error, and it must not be logged at ERROR level (each such record became a Sentry event).

    Templates run `DjangoDebugMiddleware` innermost, which hands resolver exceptions to
    `LogExceptionMiddleware` as return values; that is the path that logged this error.
    """
    middleware = [DjangoDebugMiddleware, *graphene_settings.MIDDLEWARE]
    try:
        with (
            mock.patch.object(graphene_settings, "MIDDLEWARE", middleware),
            caplog.at_level(logging.DEBUG),
        ):
            response = graphql_user_client(
                'query { users(orderBy: "drop table users") { edges { node { id } } } }'
            )
    finally:
        # `DjangoDebugMiddleware` wraps every connection's cursor and only unwraps it when the
        # query resolves `_debug`. This one doesn't, so unwrap here: otherwise the wrappers stay on
        # the connections and keep recording SQL for the rest of the tests on this worker.
        for connection in connections.all():
            unwrap_cursor(connection)
    content = response.json()

    assert content["data"]["users"] is None
    assert len(content["errors"]) == 1
    assert "drop table users is not one of the available choices" in content["errors"][0]["message"]
    assert [record for record in caplog.records if record.levelno >= logging.ERROR] == []

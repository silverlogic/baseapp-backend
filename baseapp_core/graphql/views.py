import json
import logging
from collections.abc import Generator
from contextlib import contextmanager
from typing import Any

import pghistory
from django.http.response import HttpResponseBadRequest
from graphene_django.views import GraphQLView as GrapheneGraphQLView
from graphene_django.views import HttpError
from graphql import GraphQLError, get_operation_ast, parse
from graphql.execution import ExecutionResult

try:
    import sentry_sdk
    from sentry_sdk.consts import OP
except ModuleNotFoundError:
    sentry_sdk = None

# The message graphene-django's `parse_body` answers a body that isn't valid JSON with.
INVALID_JSON_BODY_MESSAGE = "POST body sent invalid JSON."


@contextmanager
def sentry_graphql_span(operation_name, operation_type) -> Generator[None, None, None]:
    if sentry_sdk:
        op = OP.GRAPHQL_QUERY
        if operation_type == "mutation":
            op = OP.GRAPHQL_MUTATION
        elif operation_type == "subscription":
            op = OP.GRAPHQL_SUBSCRIPTION

        with sentry_sdk.start_transaction(op=op, name=operation_name):
            yield
    else:
        yield


class GraphQLView(GrapheneGraphQLView):
    def execute_graphql_request(
        self, request, data, query, variables, operation_name, show_graphiql=False
    ) -> ExecutionResult | None:
        if not query:
            if show_graphiql:
                return None
            raise HttpError(HttpResponseBadRequest("Must provide query string."))

        try:
            document = parse(query)
        except GraphQLError as e:
            # A query that fails to parse is a client mistake (a typo, a hand-written probe),
            # not a server fault: answer with the syntax error, as upstream graphene-django
            # does, without logging it at ERROR level and turning it into a Sentry event.
            return ExecutionResult(errors=[e])
        except Exception as e:
            logging.exception(e)
            return ExecutionResult(errors=[e])

        operation_ast = get_operation_ast(document, operation_name)
        operation_name = (
            operation_ast.name.value
            if operation_ast and operation_ast.name and not operation_name
            else operation_name
        )
        operation_type = operation_ast.operation.value

        with sentry_graphql_span(operation_name, operation_type):
            with pghistory.context(
                graphql_operation_name=operation_name, graphql_operation_type=operation_type
            ):
                return super().execute_graphql_request(
                    request, data, query, variables, operation_name, show_graphiql
                )

    def parse_body(self, request) -> dict[str, Any] | list[dict[str, Any]]:
        """Handle multipart request spec for multipart/form-data.

        A body that can't be decoded is a client mistake, so it gets the same 400 graphene-django
        answers for invalid JSON instead of escaping as a 500. graphene-django only catches
        `ValueError` and `TypeError`, so JSON nested deeper than the recursion limit (a
        `RecursionError`) and invalid JSON in the multipart `operations` / `map` fields used to
        crash the view.
        """
        content_type = self.get_content_type(request)
        try:
            if content_type == "multipart/form-data" and "operations" in request.POST:
                operations = json.loads(request.POST.get("operations", "{}"))
                files_map = json.loads(request.POST.get("map", "{}"))
            else:
                return super(GraphQLView, self).parse_body(request)
        except (RecursionError, ValueError):
            raise HttpError(HttpResponseBadRequest(INVALID_JSON_BODY_MESSAGE))

        from graphene_file_upload.utils import place_files_in_operations

        return place_files_in_operations(operations, files_map, request.FILES)

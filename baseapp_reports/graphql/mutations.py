import graphene
import swapper
from django.utils.translation import gettext_lazy as _
from graphql.error import GraphQLError
from graphql_relay.connection.arrayconnection import offset_to_cursor

from baseapp_core.graphql import RelayMutation, get_obj_from_relay_id, login_required
from baseapp_core.models import DocumentId

from ..permissions import ADD_REPORT_PERMISSION
from ..services import MY_REPORT_ID_ANNOTATION, REPORTS_COUNT_ANNOTATION
from ..utils import is_self_report
from .object_types import ReportsInterface

Report = swapper.load_model("baseapp_reports", "Report")
ReportType = swapper.load_model("baseapp_reports", "ReportType")
ReportObjectType = Report.get_graphql_object_type()


class ReportCreate(RelayMutation):
    report = graphene.Field(ReportObjectType._meta.connection.Edge, required=False)
    target = graphene.Field(ReportsInterface)

    class Input:
        target_object_id = graphene.ID(required=True)
        report_type_id = graphene.ID(required=True)
        report_subject = graphene.String(required=False)

    @classmethod
    @login_required
    def mutate_and_get_payload(cls, root, info, **input) -> "ReportCreate":
        # Through get_node, so a target the user can't see (node(id) returns null) can't be
        # reported, nor read back from the payload.
        target = get_obj_from_relay_id(info, input.get("target_object_id"), get_node=True)
        report_type = get_obj_from_relay_id(info, input.get("report_type_id"))
        report_subject = input.get("report_subject")

        if target is None or not info.context.user.has_perm(ADD_REPORT_PERMISSION, target):
            raise GraphQLError(
                str(_("You don't have permission to perform this action")),
                extensions={"code": "permission_required"},
            )

        if is_self_report(info.context.user, target):
            raise GraphQLError(
                str(_("You cannot report yourself")),
                extensions={"code": "invalid_action"},
            )

        report = Report.objects.create(
            user=info.context.user,
            target_document=DocumentId.get_or_create_for_object(target),
            report_type=report_type,
            report_subject=report_subject,
        )

        target.refresh_from_db()
        # The target came through get_node, whose queryset may annotate reportsCount and
        # myReport from before this report existed. refresh_from_db() keeps annotations, so
        # drop them and let the resolvers read the current values.
        for annotation in (REPORTS_COUNT_ANNOTATION, MY_REPORT_ID_ANNOTATION):
            vars(target).pop(annotation, None)

        return cls(
            report=ReportObjectType._meta.connection.Edge(node=report, cursor=offset_to_cursor(0)),
            target=target,
        )


class ReportsMutations(object):
    report_create = ReportCreate.Field()

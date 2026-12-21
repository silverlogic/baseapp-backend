from typing import TYPE_CHECKING, Optional

import graphene
import graphene_django_optimizer as gql_optimizer
import swapper
from django.apps import apps
from django.contrib.contenttypes.models import ContentType
from graphene.types.generic import GenericScalar
from graphene_django.filter import DjangoFilterConnectionField

from baseapp_core.graphql import DjangoObjectType, get_object_type_for_model
from baseapp_core.graphql import Node as RelayNode
from baseapp_core.plugins import shared_services

from ..models import default_reports_count
from ..permissions import VIEW_REPORT_PERMISSION
from ..services import MY_REPORT_ID_ANNOTATION
from .filters import ReportTypeFilter

if TYPE_CHECKING:
    from django.db.models import Model, QuerySet

Report = swapper.load_model("baseapp_reports", "Report")
ReportType = swapper.load_model("baseapp_reports", "ReportType")


class BaseReportTypeObjectType:
    # `label` is a TranslatedField, not a model field: resolve it in the request language
    # (`Accept-Language`), falling back to the first language in `settings.LANGUAGES`.
    label = graphene.String(required=True)

    class Meta:
        interfaces = (RelayNode,)
        model = ReportType
        fields = (
            "id",
            "key",
            "content_types",
            "sub_types",
            "parent_type",
        )
        filterset_class = ReportTypeFilter


class ReportTypeObjectType(
    BaseReportTypeObjectType, gql_optimizer.OptimizedDjangoObjectType, DjangoObjectType
):
    class Meta(BaseReportTypeObjectType.Meta):
        pass


class ReportsInterface(graphene.Interface):
    reports_count = GenericScalar()
    reports = DjangoFilterConnectionField(get_object_type_for_model(Report))
    my_report = graphene.Field(get_object_type_for_model(Report), required=False)

    def resolve_reports_count(self, info) -> dict[str, int]:
        if service := shared_services.get("reportable_metadata"):
            return service.get_reports_count(self)
        return default_reports_count()

    def resolve_reports(self, info, **kwargs) -> "QuerySet":
        user = info.context.user
        if not user.has_perm(VIEW_REPORT_PERMISSION):
            return Report.objects.none()

        target_content_type = ContentType.objects.get_for_model(self)
        return Report.objects.filter(
            target_document__content_type=target_content_type,
            target_document__object_id=self.pk,
        ).order_by("-created")

    def resolve_my_report(self, info, **kwargs) -> "Model | None":
        user = info.context.user
        if not user.is_authenticated:
            return None
        target_content_type = ContentType.objects.get_for_model(self)
        if hasattr(self, MY_REPORT_ID_ANNOTATION):
            # The list annotated whether the user reported this row: skip the query when
            # they didn't, and load the ones they did in one query for the whole request.
            if getattr(self, MY_REPORT_ID_ANNOTATION) is None:
                return None
            return _my_reports_by_object_id(info, target_content_type).get(self.pk)
        return Report.objects.filter(
            target_document__content_type=target_content_type,
            target_document__object_id=self.pk,
            user=user,
        ).first()


def _my_reports_by_object_id(info, content_type: ContentType) -> "dict[int, Model]":
    """The current user's reports on `content_type` targets, keyed by target pk, cached
    on the request. A user has at most one report per target (`unique_together`)."""
    cache = info.context.__dict__.setdefault("_baseapp_my_reports_by_object_id", {})
    key = (info.context.user.pk, content_type.pk)
    if key not in cache:
        from baseapp_core.hashids.strategies import (
            get_hashids_strategy_from_instance_or_cls,
        )

        # Annotate the relay id too, or `myReport { id }` looks it up once per report.
        strategy = get_hashids_strategy_from_instance_or_cls(Report)
        reports = (
            Report.objects.filter(
                user=info.context.user, target_document__content_type=content_type
            )
            .select_related("target_document")
            .annotate(**strategy.queryset_annotator.get_annotations(Report))
        )
        cache[key] = {report.target_document.object_id: report for report in reports}
    return cache[key]


class BaseReportObjectType:
    target = graphene.Field(RelayNode)

    class Meta:
        interfaces = (RelayNode,)
        model = Report
        fields = (
            "id",
            "user",
            "report_type",
            "report_subject",
            "created",
            "modified",
            "target",
        )
        filter_fields = {
            "id": ["exact"],
        }

    @classmethod
    def get_node(cls, info: graphene.ResolveInfo, node_id: str) -> Optional["BaseReportObjectType"]:
        node = super().get_node(info, node_id)
        if not info.context.user.has_perm(VIEW_REPORT_PERMISSION, node):
            return None
        return node

    def resolve_target(root, info: graphene.ResolveInfo, **kwargs) -> "Model | None":
        # The target isn't loaded through its type's get_node, so a comment the user may not
        # view (for example on a target whose comments went private after the report) gives
        # null, as on node(id). Other targets are returned unchanged.
        target = root.target
        if target is not None and apps.is_installed("baseapp_comments"):
            from baseapp_comments.graphql.object_types import viewable_comment

            return viewable_comment(target, info)
        return target

    @classmethod
    def get_queryset(cls, queryset, info) -> "QuerySet":
        return super().get_queryset(queryset, info)


class ReportObjectType(
    BaseReportObjectType, gql_optimizer.OptimizedDjangoObjectType, DjangoObjectType
):
    class Meta(BaseReportObjectType.Meta):
        pass

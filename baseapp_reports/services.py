from __future__ import annotations

from typing import TYPE_CHECKING

import swapper
from django.apps import apps
from django.contrib.contenttypes.models import ContentType
from django.db.models import OuterRef, Subquery

from baseapp_core.plugins import SharedServiceProvider

from .models import default_reports_count

if TYPE_CHECKING:
    from django.contrib.auth.models import AbstractBaseUser, AnonymousUser
    from django.db.models import Model, QuerySet

# Set by `ReportableMetadataService.annotate_my_report_queryset`: the pk of the current
# user's report on the row, or `None`. `ReportsInterface.resolve_my_report` reads it.
MY_REPORT_ID_ANNOTATION = "_my_report_id"
# Set by `ReportableMetadata.annotate_queryset`: the row's `reports_count` dict.
REPORTS_COUNT_ANNOTATION = "_reportable_reports_count"


class ReportableMetadataService(SharedServiceProvider):
    """
    Service that provides reportable metadata (per-type report counts) for any object
    that has a `DocumentId`. Registered in `apps.py` `ready()`.

    Mirrors `baseapp_comments.CommentableMetadataService` and
    `baseapp_follows.FollowableMetadataService` so resolvers and
    `pre_optimization_hook` consumers can stay consistent across packages.
    """

    @property
    def service_name(self) -> str:
        return "reportable_metadata"

    def is_available(self) -> bool:
        return apps.is_installed("baseapp_reports")

    def _get_model(self) -> type[Model]:
        return swapper.load_model("baseapp_reports", "ReportableMetadata")

    def get_metadata(self, obj) -> Model | None:
        """Return `ReportableMetadata` for `obj`, or `None` if not found."""
        return self._get_model().get_for_object(obj)

    def get_or_create_metadata(self, obj) -> Model | None:
        """Return or create `ReportableMetadata` for `obj`."""
        return self._get_model().get_or_create_for_object(obj)

    def get_reports_count(self, obj) -> dict:
        """Return reports count dict for `obj`. Uses annotation if available."""
        if hasattr(obj, REPORTS_COUNT_ANNOTATION):
            val = getattr(obj, REPORTS_COUNT_ANNOTATION)
            return val if val is not None else default_reports_count()
        metadata = self.get_metadata(obj)
        return metadata.reports_count if metadata else default_reports_count()

    def annotate_queryset(self, queryset) -> QuerySet:
        """Annotate `queryset` with reportable metadata for N+1 prevention."""
        return self._get_model().annotate_queryset(queryset)

    def annotate_my_report_queryset(
        self, queryset, user: AbstractBaseUser | AnonymousUser | None
    ) -> QuerySet:
        """
        Annotate `queryset` with the pk of `user`'s report on each row, so a list that
        selects `myReport` knows which rows have one without a query per row. Rows the
        user didn't report resolve `myReport` to `None` with no query; the reports that do
        exist are loaded in one query per request (see `ReportsInterface.resolve_my_report`).
        Anonymous users get no annotation: `myReport` is always `None` for them.
        """
        if user is None or not user.is_authenticated:
            return queryset
        Report = swapper.load_model("baseapp_reports", "Report")
        content_type = ContentType.objects.get_for_model(queryset.model)
        my_reports = Report.objects.filter(
            user_id=user.pk,
            target_document__content_type=content_type,
            target_document__object_id=OuterRef("pk"),
        )
        return queryset.annotate(**{MY_REPORT_ID_ANNOTATION: Subquery(my_reports.values("pk")[:1])})

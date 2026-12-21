from typing import TYPE_CHECKING

import swapper
from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.db import models
from django.db.models import Count, OuterRef, Subquery, Value
from django.db.models.functions import Coalesce
from django.utils.translation import gettext_lazy as _
from model_utils.models import TimeStampedModel
from translated_fields.utils import TranslatedFieldWithFallback

from baseapp_core.graphql import RelayModel
from baseapp_core.models import (
    DocumentIdMixin,
    DocumentIdTargetMixin,
    DocumentIdUniqueTargetMixin,
)

if TYPE_CHECKING:
    from baseapp_core.graphql import DjangoObjectType

# Set by `ReportableMetadata.annotate_queryset`; `ReportableMetadataService.get_reports_count`
# reads it in place of the metadata row.
REPORTS_COUNT_ANNOTATION = "_reportable_reports_count"


def default_reports_count() -> dict[str, int]:
    return {"total": 0}


def default_reports_count_full() -> dict[str, int]:
    d = default_reports_count()

    ReportTypeModel = swapper.load_model("baseapp_reports", "ReportType")

    for report_type in ReportTypeModel.objects.all():
        d[report_type.key] = 0

    return d


class AbstractReportType(DocumentIdMixin, RelayModel, TimeStampedModel):
    key = models.CharField(_("key"), max_length=255, unique=True)
    # One column per entry in `settings.LANGUAGES` (`label_en`, `label_es`, ...). Only the
    # first language is required; `label` reads the active language and falls back to it.
    label = TranslatedFieldWithFallback(models.CharField(_("label"), max_length=255))
    content_types = models.ManyToManyField(
        ContentType,
        verbose_name=_("content types"),
        blank=True,
        related_name="report_types",
    )
    parent_type = models.ForeignKey(
        swapper.get_model_name("baseapp_reports", "ReportType"),
        verbose_name=_("parent type"),
        blank=True,
        null=True,
        on_delete=models.SET_NULL,
        related_name="sub_types",
    )

    class Meta:
        abstract = True
        swappable = swapper.swappable_setting("baseapp_reports", "ReportType")
        verbose_name = _("report type")
        verbose_name_plural = _("report types")

    def __str__(self) -> str:
        return self.label

    @classmethod
    def get_graphql_object_type(cls) -> type["DjangoObjectType"]:
        from .graphql.object_types import ReportTypeObjectType

        return ReportTypeObjectType


class AbstractReport(DocumentIdTargetMixin, DocumentIdMixin, RelayModel, TimeStampedModel):
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        verbose_name=_("user"),
        related_name="reports",
        on_delete=models.CASCADE,
    )
    report_type = models.ForeignKey(
        swapper.get_model_name("baseapp_reports", "ReportType"),
        verbose_name=_("report type"),
        related_name="reports",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
    )
    report_subject = models.TextField(_("report subject"), blank=True, null=True)

    class Meta:
        abstract = True
        swappable = swapper.swappable_setting("baseapp_reports", "Report")
        unique_together = [["user", "target_document"]]
        verbose_name = _("report")
        verbose_name_plural = _("reports")

    def __str__(self) -> str:
        return "Report (%s) #%s by %s" % (
            self.report_type,
            self.id,
            self.user.first_name,
        )

    def save(self, *args, **kwargs) -> None:
        super().save(*args, **kwargs)
        self.update_reports_count(self.target)

    def delete(self, *args, **kwargs) -> None:
        target = self.target
        super().delete(*args, **kwargs)
        self.update_reports_count(target)

    @classmethod
    def update_reports_count(cls, target) -> None:
        """Recompute and persist `reports_count` on `ReportableMetadata` for `target`."""
        if not target:
            return

        ReportableMetadata = swapper.load_model("baseapp_reports", "ReportableMetadata")
        metadata = ReportableMetadata.get_or_create_for_object(target)
        if metadata is None:
            return

        counts = default_reports_count_full()
        rows = (
            cls.objects.filter(
                target_document=metadata.target_id,
                report_type__isnull=False,
            )
            .values("report_type__key")
            .annotate(n=Count("id"))
        )
        for row in rows:
            key = row["report_type__key"]
            n = row["n"]
            if key in counts:
                counts[key] = n
            counts["total"] += n

        metadata.reports_count = counts
        metadata.save(update_fields=["reports_count", "modified"])

    @classmethod
    def get_graphql_object_type(cls) -> type["DjangoObjectType"]:
        from .graphql.object_types import ReportObjectType

        return ReportObjectType


class AbstractReportableMetadata(DocumentIdUniqueTargetMixin, TimeStampedModel):
    """
    Stores reporting metadata (per-type counts) for any documentable object.
    Linked to `DocumentId` instead of adding columns to each reportable model,
    following the plugin architecture pattern for loose coupling.
    """

    reports_count = models.JSONField(
        default=default_reports_count,
        verbose_name=_("reports count"),
        editable=False,
    )

    class Meta:
        abstract = True
        swappable = swapper.swappable_setting("baseapp_reports", "ReportableMetadata")
        verbose_name = _("reportable metadata")
        verbose_name_plural = _("reportable metadata")

    def __str__(self) -> str:
        return f"ReportableMetadata for {self.target}"

    @classmethod
    def annotate_queryset(cls, queryset) -> models.QuerySet:
        """
        Annotate `queryset` with reportable metadata to prevent N+1 queries when
        resolving `reports_count` for many rows of the same model.
        Adds `REPORTS_COUNT_ANNOTATION` (zero-total dict when no metadata row exists).
        """
        model_cls = queryset.model
        ct_id = ContentType.objects.get_for_model(model_cls).pk
        metadata_qs = cls.objects.filter(
            target__content_type_id=ct_id,
            target__object_id=OuterRef("pk"),
        )
        return queryset.annotate(
            **{
                REPORTS_COUNT_ANNOTATION: Coalesce(
                    Subquery(metadata_qs.values("reports_count")[:1]),
                    Value(default_reports_count(), output_field=models.JSONField()),
                ),
            },
        )

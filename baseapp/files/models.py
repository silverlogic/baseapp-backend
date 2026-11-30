from typing import TYPE_CHECKING

import pgtrigger
import swapper
from django.apps import apps
from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import OuterRef, Subquery, Value
from django.db.models.functions import Coalesce
from django.utils.translation import gettext_lazy as _
from model_utils.models import TimeStampedModel

from baseapp_core.graphql import RelayModel
from baseapp_core.models import (
    DocumentId,
    DocumentIdMixin,
    DocumentIdUniqueTargetMixin,
)
from baseapp_core.pghelpers import pgtrigger_register_default_track
from baseapp_core.swapper import init_swapped_models

from .storage import get_files_storage
from .storage.base import file_upload_to
from .utils import default_files_count

if TYPE_CHECKING:
    from baseapp_core.graphql import DjangoObjectType


class FileTargetCountFunc(pgtrigger.Func):
    """
    Reusable pgtrigger function for updating FileTarget counts.
    Dynamically resolves table names for swappable models.

    Only completed uploads are counted: a file is attached when its upload starts, so a
    pending, failed or aborted one must not count as one of the target's files.
    """

    def render(
        self,
        meta=None,
        fields=None,
        columns=None,
        **kwargs,
    ) -> str:
        FileTarget = swapper.load_model("baseapp_files", "FileTarget")
        return self.func.format(
            file_table=meta.db_table,
            file_target_table=FileTarget._meta.db_table,
            completed=AbstractFile.UploadStatus.COMPLETED.value,
        )


def file_target_insert_trigger() -> pgtrigger.Trigger:
    """Trigger to update FileTarget counts when a file is inserted."""
    return pgtrigger.Trigger(
        name="update_file_target_on_insert",
        level=pgtrigger.Row,
        when=pgtrigger.After,
        operation=pgtrigger.Insert,
        func=FileTargetCountFunc("""
            DECLARE
                new_counts JSONB;
            BEGIN
                IF NEW.parent_id IS NOT NULL THEN
                    -- Calculate new counts
                    SELECT COALESCE(
                        jsonb_object_agg(
                            file_content_type,
                            count
                        ) || jsonb_build_object('total', SUM(count)),
                        '{{"total": 0}}'::jsonb
                    ) INTO new_counts
                    FROM (
                        SELECT
                            COALESCE(file_content_type, 'unknown') as file_content_type,
                            COUNT(*)::int as count
                        FROM {file_table}
                        WHERE parent_id = NEW.parent_id AND upload_status = '{completed}'
                        GROUP BY file_content_type
                    ) counts;

                    -- Insert or update FileTarget
                    INSERT INTO {file_target_table} (target_id, files_count, is_files_enabled)
                    VALUES (NEW.parent_id, new_counts, true)
                    ON CONFLICT (target_id)
                    DO UPDATE SET files_count = new_counts;
                END IF;
                RETURN NEW;
            END;
            """),
    )


def file_target_update_trigger() -> pgtrigger.Trigger:
    """Trigger to update FileTarget counts when a file's parent is updated."""
    return pgtrigger.Trigger(
        name="update_file_target_on_update",
        level=pgtrigger.Row,
        when=pgtrigger.After,
        operation=pgtrigger.Update,
        func=FileTargetCountFunc("""
            DECLARE
                new_counts JSONB;
                old_counts JSONB;
            BEGIN
                -- Update old parent if it changed
                IF OLD.parent_id IS DISTINCT FROM NEW.parent_id
                    AND OLD.parent_id IS NOT NULL THEN

                    SELECT COALESCE(
                        jsonb_object_agg(
                            file_content_type,
                            count
                        ) || jsonb_build_object('total', SUM(count)),
                        '{{"total": 0}}'::jsonb
                    ) INTO old_counts
                    FROM (
                        SELECT
                            COALESCE(file_content_type, 'unknown') as file_content_type,
                            COUNT(*)::int as count
                        FROM {file_table}
                        WHERE parent_id = OLD.parent_id AND upload_status = '{completed}'
                        GROUP BY file_content_type
                    ) counts;

                    UPDATE {file_target_table} SET files_count = old_counts
                    WHERE target_id = OLD.parent_id;
                END IF;

                -- Update new parent
                IF NEW.parent_id IS NOT NULL THEN
                    SELECT COALESCE(
                        jsonb_object_agg(
                            file_content_type,
                            count
                        ) || jsonb_build_object('total', SUM(count)),
                        '{{"total": 0}}'::jsonb
                    ) INTO new_counts
                    FROM (
                        SELECT
                            COALESCE(file_content_type, 'unknown') as file_content_type,
                            COUNT(*)::int as count
                        FROM {file_table}
                        WHERE parent_id = NEW.parent_id AND upload_status = '{completed}'
                        GROUP BY file_content_type
                    ) counts;

                    INSERT INTO {file_target_table} (target_id, files_count, is_files_enabled)
                    VALUES (NEW.parent_id, new_counts, true)
                    ON CONFLICT (target_id)
                    DO UPDATE SET files_count = new_counts;
                END IF;

                RETURN NEW;
            END;
            """),
    )


def file_target_delete_trigger() -> pgtrigger.Trigger:
    """Trigger to update FileTarget counts when a file is deleted."""
    return pgtrigger.Trigger(
        name="update_file_target_on_delete",
        level=pgtrigger.Row,
        when=pgtrigger.After,
        operation=pgtrigger.Delete,
        func=FileTargetCountFunc("""
            DECLARE
                new_counts JSONB;
            BEGIN
                IF OLD.parent_id IS NOT NULL THEN
                    SELECT COALESCE(
                        jsonb_object_agg(
                            file_content_type,
                            count
                        ) || jsonb_build_object('total', SUM(count)),
                        '{{"total": 0}}'::jsonb
                    ) INTO new_counts
                    FROM (
                        SELECT
                            COALESCE(file_content_type, 'unknown') as file_content_type,
                            COUNT(*)::int as count
                        FROM {file_table}
                        WHERE parent_id = OLD.parent_id AND upload_status = '{completed}'
                        GROUP BY file_content_type
                    ) counts;

                    UPDATE {file_target_table} SET files_count = new_counts
                    WHERE target_id = OLD.parent_id;
                END IF;

                RETURN OLD;
            END;
            """),
    )


class AbstractFileTarget(DocumentIdUniqueTargetMixin):
    # Override only to keep the existing related_name/help_text (avoids a no-op
    # AlterField migration on the concrete swappable models); get_for_object and
    # get_or_create_for_object are inherited from the mixin.
    target = models.OneToOneField(
        DocumentId,
        on_delete=models.CASCADE,
        primary_key=True,
        related_name="file_target",
        verbose_name=_("target"),
        help_text=_("The document this file target belongs to"),
    )

    files_count = models.JSONField(
        default=default_files_count,
        verbose_name=_("files count"),
        help_text=_("Per-content-type file counts for the target"),
    )
    is_files_enabled = models.BooleanField(
        default=True,
        verbose_name=_("is files enabled"),
        help_text=_("Whether files can be attached to the target"),
    )

    class Meta:
        abstract = True
        verbose_name = _("file target")
        verbose_name_plural = _("file targets")
        swappable = swapper.swappable_setting("baseapp_files", "FileTarget")

    def __str__(self) -> str:
        return f"FileTarget for {self.target}"

    @classmethod
    def annotate_queryset(cls, queryset: models.QuerySet) -> models.QuerySet:
        """
        Annotate `queryset` with file-target metadata so the FilesInterface
        resolvers (`files_count`, `is_files_enabled`) don't N+1. Reads the
        annotated values via `FilesMetadataService`. Mirrors
        `ReactableMetadata.annotate_queryset`, minus a flat count expression —
        no consumer filters/orders files by count, so that extra subquery is
        omitted; add it here (as reactions does with `reactions_count_total`)
        if a FileFilter ever needs it.
        """
        model_cls = queryset.model
        ct_id = ContentType.objects.get_for_model(model_cls).pk
        file_target_qs = cls.objects.filter(
            target__content_type_id=ct_id,
            target__object_id=OuterRef("pk"),
        )
        return queryset.annotate(
            _file_target_files_count=Subquery(file_target_qs.values("files_count")[:1]),
            _file_target_is_files_enabled=Coalesce(
                Subquery(
                    file_target_qs.values("is_files_enabled")[:1],
                    output_field=models.BooleanField(),
                ),
                Value(True),
            ),
        )


file_inheritances = []

if apps.is_installed("baseapp_profiles"):

    class ProfileMixin(models.Model):
        profile = models.ForeignKey(
            swapper.get_model_name("baseapp_profiles", "Profile"),
            verbose_name=_("profile"),
            related_name="files",
            on_delete=models.SET_NULL,
            null=True,
            blank=True,
        )

        class Meta:
            abstract = True

    file_inheritances.append(ProfileMixin)


class AbstractFile(*file_inheritances, DocumentIdMixin, RelayModel, TimeStampedModel):
    parent = models.ForeignKey(
        DocumentId,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="files",
        verbose_name=_("parent"),
        help_text=_("The parent document this file belongs to"),
    )

    file_content_type = models.CharField(
        max_length=150,
        blank=True,
        default="",
        verbose_name=_("content type"),
        help_text=_("MIME type of the uploaded file"),
    )
    file_name = models.CharField(
        max_length=512,
        blank=True,
        default="",
        verbose_name=_("file name"),
        help_text=_("Original name of the uploaded file"),
    )
    file_size = models.PositiveBigIntegerField(
        null=True,
        verbose_name=_("file size"),
        help_text=_("File size in bytes"),
    )
    file = models.FileField(
        max_length=512,
        # Inside the folder `get_upload_folder` names, like uploads.
        upload_to=file_upload_to,
        # BASEAPP_FILES_STORAGE; a callable so a project can switch to private storage.
        storage=get_files_storage,
        verbose_name=_("file"),
        help_text=_("The stored file"),
    )

    name = models.CharField(
        max_length=512,
        blank=True,
        default="",
        verbose_name=_("name"),
        help_text=_("Display name for the file"),
    )
    description = models.TextField(
        blank=True,
        default="",
        verbose_name=_("description"),
        help_text=_("Optional description of the file"),
    )

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        related_name="files_created",
        on_delete=models.CASCADE,
        null=True,
        verbose_name=_("created by"),
        help_text=_("The user who uploaded the file"),
    )

    # Upload status tracking
    class UploadStatus(models.TextChoices):
        PENDING = "pending", _("Pending Upload")
        UPLOADING = "uploading", _("Upload in Progress")
        COMPLETED = "completed", _("Upload Completed")
        FAILED = "failed", _("Upload Failed")
        ABORTED = "aborted", _("Upload Aborted")

    upload_status = models.CharField(
        max_length=20,
        choices=UploadStatus.choices,
        default=UploadStatus.COMPLETED,
        db_index=True,
        verbose_name=_("upload status"),
        help_text=_("Status of the file upload"),
    )

    # S3 multipart upload tracking ("" when there is no active multipart upload)
    upload_id = models.CharField(
        max_length=512,
        blank=True,
        default="",
        verbose_name=_("upload ID"),
        help_text=_("S3 multipart upload ID for in-progress uploads"),
    )

    # Where an upload is written, fixed when it starts ("" for uploads started before it was kept)
    upload_storage_name = models.CharField(
        max_length=512,
        blank=True,
        default="",
        verbose_name=_("upload storage name"),
        help_text=_("Storage name the upload is written to, fixed when the upload starts"),
    )

    # Metadata for multipart uploads
    total_parts = models.PositiveIntegerField(
        null=True,
        blank=True,
        verbose_name=_("total parts"),
        help_text=_("Total number of parts for multipart upload"),
    )

    uploaded_parts = models.JSONField(
        null=True,
        blank=True,
        default=dict,
        verbose_name=_("uploaded parts"),
        help_text=_("Tracking uploaded parts with ETags"),
    )

    # Upload expiration for cleanup
    upload_expires_at = models.DateTimeField(
        null=True,
        blank=True,
        db_index=True,
        verbose_name=_("upload expires at"),
        help_text=_("Expiration time for pending uploads"),
    )

    def get_upload_folder(self) -> str:
        """
        Folder, inside the files storage, that this file is stored in. Read when its upload
        starts (or when it is saved directly); the name it produces is kept from then on.

        Override it in a concrete model to partition files, e.g. per tenant or per parent
        object. Use identifiers that are not personal data, since they end up in the URL.
        It must be a plain relative path (``a/b``) that leaves room for the generated name in
        the 512-character ``file`` field: ``.`` and ``..`` segments, empty segments,
        backslashes and over-long folders are rejected with ``ValueError``.
        """
        return "files"

    def save(self, *args, **kwargs) -> None:
        """
        Validate that files are enabled for the parent object before saving.
        """
        if self.parent_id:
            FileTarget = swapper.load_model("baseapp_files", "FileTarget")
            try:
                file_target = FileTarget.objects.get(target_id=self.parent_id)
                if not file_target.is_files_enabled:
                    raise ValidationError(
                        _("Files are not enabled for this object."),
                        code="files_disabled",
                    )
            except FileTarget.DoesNotExist:
                # If FileTarget doesn't exist, it will be created by the trigger
                # and is_files_enabled defaults to True, so we allow the save
                pass

        super().save(*args, **kwargs)

    class Meta:
        abstract = True
        verbose_name = _("file")
        verbose_name_plural = _("files")
        swappable = swapper.swappable_setting("baseapp_files", "File")

    def __str__(self) -> str:
        return self.name or self.file_name or super().__str__()

    @classmethod
    def get_graphql_object_type(cls) -> type["DjangoObjectType"]:
        from .graphql.object_types import FileObjectType

        return FileObjectType


# Resolve the concrete swap target (e.g. files.File) so the count triggers are
# attached to the real table. Consumers can override these via
# `@pgtrigger_register_track(...)` on their concrete model.
File = init_swapped_models([("baseapp_files", "File")])

pgtrigger_register_default_track(
    File,
    [
        file_target_insert_trigger(),
        file_target_update_trigger(),
        file_target_delete_trigger(),
    ],
)

import swapper
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.test import TestCase

from baseapp.files.utils import (
    default_files_count,
    get_or_create_file_target,
    recalculate_files_count,
    set_files_parent,
)
from baseapp_comments.tests.factories import CommentFactory
from baseapp_core.models import DocumentId

File = swapper.load_model("baseapp_files", "File")
FileTarget = swapper.load_model("baseapp_files", "FileTarget")
Comment = swapper.load_model("baseapp_comments", "Comment")


def get_or_create_document_id(obj) -> DocumentId:
    """Helper to get or create a DocumentId for an object."""
    ct = ContentType.objects.get_for_model(obj, for_concrete_model=False)
    document_id, _ = DocumentId.objects.get_or_create(
        content_type=ct,
        object_id=obj.pk,
    )
    return document_id


class FileModelTest(TestCase):
    def test_create_file(self) -> None:
        File.objects.create()
        self.assertEqual(File.objects.count(), 1)

    def test_comment_files_count(self) -> None:
        comment = CommentFactory()
        parent_doc_id = get_or_create_document_id(comment)

        File.objects.create(parent=parent_doc_id)

        self.assertEqual(comment.files.count(), 1)


class FileTargetTest(TestCase):
    def test_file_target_creation(self) -> None:
        comment = CommentFactory()
        file_target = comment.get_file_target()

        self.assertIsNotNone(file_target)
        self.assertEqual(file_target.target.object_id, comment.pk)
        self.assertTrue(file_target.is_files_enabled)
        self.assertEqual(file_target.files_count, {"total": 0})

    def test_file_target_str_method(self) -> None:
        comment = CommentFactory()
        file_target = comment.get_file_target()

        expected_str = f"FileTarget for {file_target.target}"
        self.assertEqual(str(file_target), expected_str)

    def test_file_target_unique_constraint(self) -> None:
        comment = CommentFactory()
        doc_id = get_or_create_document_id(comment)

        FileTarget.objects.create(target=doc_id)

        file_target2, created = FileTarget.objects.get_or_create(target=doc_id)

        self.assertFalse(created)
        self.assertEqual(FileTarget.objects.count(), 1)

    def test_file_target_files_count_update_single_type(self) -> None:
        comment = CommentFactory()
        parent_doc_id = get_or_create_document_id(comment)

        File.objects.create(
            parent=parent_doc_id,
            file_content_type="image/png",
        )

        file_target = comment.get_file_target()
        self.assertEqual(file_target.files_count["total"], 1)
        self.assertEqual(file_target.files_count.get("image/png"), 1)

    def test_file_target_files_count_update_multiple_types(self) -> None:
        comment = CommentFactory()
        parent_doc_id = get_or_create_document_id(comment)

        File.objects.create(
            parent=parent_doc_id,
            file_content_type="image/png",
        )
        File.objects.create(
            parent=parent_doc_id,
            file_content_type="image/jpeg",
        )
        File.objects.create(
            parent=parent_doc_id,
            file_content_type="image/png",
        )

        file_target = comment.get_file_target()
        self.assertEqual(file_target.files_count["total"], 3)
        self.assertEqual(file_target.files_count.get("image/png"), 2)
        self.assertEqual(file_target.files_count.get("image/jpeg"), 1)

    def test_file_target_files_count_skips_uploads_that_are_not_completed(self) -> None:
        comment = CommentFactory()
        parent_doc_id = get_or_create_document_id(comment)

        for upload_status in (
            File.UploadStatus.PENDING,
            File.UploadStatus.UPLOADING,
            File.UploadStatus.FAILED,
            File.UploadStatus.ABORTED,
        ):
            File.objects.create(
                parent=parent_doc_id, file_content_type="video/mp4", upload_status=upload_status
            )

        self.assertEqual(comment.get_file_target().files_count, {"total": 0})

    def test_file_target_files_count_includes_an_upload_once_it_completes(self) -> None:
        comment = CommentFactory()
        file_obj = File.objects.create(
            parent=get_or_create_document_id(comment),
            file_content_type="video/mp4",
            upload_status=File.UploadStatus.UPLOADING,
        )

        file_obj.upload_status = File.UploadStatus.COMPLETED
        file_obj.save(update_fields=["upload_status"])

        self.assertEqual(comment.get_file_target().files_count, {"total": 1, "video/mp4": 1})

    def test_file_target_files_count_drops_an_upload_that_fails(self) -> None:
        comment = CommentFactory()
        file_obj = File.objects.create(
            parent=get_or_create_document_id(comment), file_content_type="video/mp4"
        )

        file_obj.upload_status = File.UploadStatus.FAILED
        file_obj.save(update_fields=["upload_status"])

        self.assertEqual(comment.get_file_target().files_count, {"total": 0})

    def test_file_target_is_files_enabled_can_be_disabled(self) -> None:
        comment = CommentFactory()
        file_target = comment.get_file_target()

        file_target.is_files_enabled = False
        file_target.save()

        self.assertFalse(comment.is_files_enabled)

    def test_cannot_attach_file_when_files_disabled(self) -> None:
        comment = CommentFactory()
        parent_doc_id = get_or_create_document_id(comment)

        # Create FileTarget with is_files_enabled=False
        file_target = comment.get_file_target()
        file_target.is_files_enabled = False
        file_target.save()

        # Try to create a file for this comment
        with self.assertRaises(ValidationError) as cm:
            File.objects.create(
                parent=parent_doc_id,
                file_content_type="image/png",
            )

        self.assertEqual(cm.exception.code, "files_disabled")
        self.assertIn("Files are not enabled", str(cm.exception))

    def test_can_attach_file_when_files_enabled(self) -> None:
        comment = CommentFactory()
        parent_doc_id = get_or_create_document_id(comment)

        # Create FileTarget with is_files_enabled=True (default)
        file_target = comment.get_file_target()
        self.assertTrue(file_target.is_files_enabled)

        # This should work without raising an error
        file_obj = File.objects.create(
            parent=parent_doc_id,
            file_content_type="image/png",
        )

        self.assertIsNotNone(file_obj.pk)
        self.assertEqual(file_obj.parent.object_id, comment.pk)

    def test_fileable_model_properties(self) -> None:
        comment = CommentFactory()

        self.assertTrue(comment.is_files_enabled)
        self.assertEqual(comment.files_count, {"total": 0})

    def test_fileable_model_properties_multiple_accesses(self) -> None:
        comment = CommentFactory()

        files_count_1 = comment.files_count
        files_count_2 = comment.files_count

        self.assertEqual(files_count_1, files_count_2)
        self.assertEqual(FileTarget.objects.count(), 1)


class FileUtilsTest(TestCase):
    def test_default_files_count(self) -> None:
        result = default_files_count()
        self.assertEqual(result, {"total": 0})

    def test_get_or_create_file_target_creates_new(self) -> None:
        comment = CommentFactory()

        initial_count = FileTarget.objects.count()
        file_target = get_or_create_file_target(comment)

        self.assertEqual(FileTarget.objects.count(), initial_count + 1)
        self.assertEqual(file_target.target.object_id, comment.pk)

    def test_get_or_create_file_target_gets_existing(self) -> None:
        comment = CommentFactory()

        file_target1 = get_or_create_file_target(comment)
        file_target2 = get_or_create_file_target(comment)

        self.assertEqual(file_target1.pk, file_target2.pk)
        self.assertEqual(FileTarget.objects.count(), 1)

    def test_get_or_create_file_target_returns_none_for_unsaved_object(self) -> None:
        """An unsaved object has no pk, so the mixin guards against a NULL
        primary key instead of raising IntegrityError."""
        Comment = CommentFactory._meta.model

        self.assertIsNone(get_or_create_file_target(Comment()))
        self.assertIsNone(get_or_create_file_target(None))
        self.assertEqual(FileTarget.objects.count(), 0)

    def test_recalculate_files_count_with_none(self) -> None:
        recalculate_files_count(None)

    def test_recalculate_files_count_empty(self) -> None:
        comment = CommentFactory()
        recalculate_files_count(comment)

        file_target = comment.get_file_target()
        self.assertEqual(file_target.files_count, {"total": 0})

    def test_recalculate_files_count_skips_uploads_that_are_not_completed(self) -> None:
        comment = CommentFactory()
        parent_doc_id = get_or_create_document_id(comment)
        File.objects.create(parent=parent_doc_id, file_content_type="image/png")
        File.objects.create(
            parent=parent_doc_id,
            file_content_type="image/png",
            upload_status=File.UploadStatus.UPLOADING,
        )

        recalculate_files_count(comment)

        self.assertEqual(comment.get_file_target().files_count, {"total": 1, "image/png": 1})

    def test_recalculate_files_count_with_files(self) -> None:
        comment = CommentFactory()
        parent_doc_id = get_or_create_document_id(comment)

        File.objects.create(
            parent=parent_doc_id,
            file_content_type="image/png",
        )

        recalculate_files_count(comment)

        file_target = comment.get_file_target()
        self.assertEqual(file_target.files_count["total"], 1)

    def test_set_files_parent_with_empty_list(self) -> None:
        comment = CommentFactory()
        set_files_parent(comment, [])

    def test_set_files_parent_with_none(self) -> None:
        comment = CommentFactory()
        set_files_parent(comment, None)

    def test_set_files_parent_moves_file(self) -> None:
        comment1 = CommentFactory()
        comment2 = CommentFactory()
        parent_doc_id1 = get_or_create_document_id(comment1)

        file_obj = File.objects.create(
            parent=parent_doc_id1,
            file_content_type="image/png",
        )

        set_files_parent(comment2, [file_obj])

        file_obj.refresh_from_db()
        self.assertEqual(file_obj.parent.object_id, comment2.pk)

        file_target1 = comment1.get_file_target()
        file_target2 = comment2.get_file_target()
        self.assertEqual(file_target1.files_count["total"], 0)
        self.assertEqual(file_target2.files_count["total"], 1)

    def test_set_files_parent_same_parent(self) -> None:
        comment = CommentFactory()
        parent_doc_id = get_or_create_document_id(comment)

        file_obj = File.objects.create(parent=parent_doc_id)

        set_files_parent(comment, [file_obj])

        file_obj.refresh_from_db()
        self.assertEqual(file_obj.parent.object_id, comment.pk)


class FileTargetSignalsTest(TestCase):
    def test_file_creation_updates_file_target(self) -> None:
        comment = CommentFactory()
        comment_content_type = ContentType.objects.get_for_model(Comment)
        parent_doc_id = get_or_create_document_id(comment)

        File.objects.create(
            parent=parent_doc_id,
            file_content_type="image/png",
        )

        file_target = FileTarget.objects.get(
            target__content_type=comment_content_type,
            target__object_id=comment.pk,
        )
        self.assertEqual(file_target.files_count["total"], 1)

    def test_file_deletion_updates_file_target(self) -> None:
        comment = CommentFactory()
        comment_content_type = ContentType.objects.get_for_model(Comment)
        parent_doc_id = get_or_create_document_id(comment)

        file_obj = File.objects.create(
            parent=parent_doc_id,
            file_content_type="image/png",
        )

        file_obj.delete()

        file_target = FileTarget.objects.get(
            target__content_type=comment_content_type,
            target__object_id=comment.pk,
        )
        self.assertEqual(file_target.files_count["total"], 0)

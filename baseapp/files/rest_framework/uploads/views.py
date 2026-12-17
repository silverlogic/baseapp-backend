import logging
from typing import TYPE_CHECKING

import swapper
from django.utils.translation import gettext_lazy as _
from rest_framework import status, viewsets
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.response import Response
from rest_framework.serializers import Serializer
from rest_framework.throttling import BaseThrottle

from baseapp_core.rest_framework.decorators import action
from baseapp_profiles.rest_framework import CurrentProfileMixin

from ...services.upload_service import UploadService
from ...tokens import AnonymousUploadToken, bind_upload_tokens
from ..utils import enforce_can_attach_to_parent
from .permissions import IsAuthenticatedOrAnonymousUploads
from .serializers import (
    CompleteUploadSerializer,
    InitiateUploadSerializer,
    UploadResponseSerializer,
)
from .throttles import AnonymousUploadThrottle

if TYPE_CHECKING:
    from ...models import AbstractFile

logger = logging.getLogger(__name__)

File = swapper.load_model("baseapp_files", "File")
file_app_label = File._meta.app_label
file_model_name = File._meta.model_name.lower()


class FileUploadViewSet(CurrentProfileMixin, viewsets.GenericViewSet):
    """
    ViewSet for managing multipart file uploads.

    Endpoints:
        POST /v1/files/uploads/ - Initiate upload
        POST /v1/files/uploads/{public_id}/complete - Complete upload
        DELETE /v1/files/uploads/{public_id} - Abort upload

    Note: Part uploads for local storage use presigned URLs handled by PresignedUploadViewSet

    With ``BASEAPP_FILES_ALLOW_ANONYMOUS_UPLOADS`` on, anonymous callers may upload too:
    initiate returns an ``upload_token`` that they send back in ``X-File-Upload-Token``
    to complete or abort.
    """

    queryset = File.objects.all()
    permission_classes = [IsAuthenticatedOrAnonymousUploads]
    lookup_field = "pk"
    lookup_url_kwarg = "pk"

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.upload_service = UploadService()

    def get_object(self) -> "AbstractFile":
        """Look up file by public_id instead of primary key."""
        lookup_url_kwarg = self.lookup_url_kwarg or self.lookup_field
        public_id = self.kwargs[lookup_url_kwarg]

        obj = File.get_by_public_id(public_id)
        if obj is None:
            from rest_framework.exceptions import NotFound

            raise NotFound(_("File not found"))

        self.check_object_permissions(self.request, obj)
        return obj

    def get_throttles(self) -> list[BaseThrottle]:
        throttles = super().get_throttles()
        if self.action == "create":
            throttles.append(AnonymousUploadThrottle())
        return throttles

    def get_serializer_class(self) -> type[Serializer]:
        if self.action == "create":
            return InitiateUploadSerializer
        elif self.action == "complete":
            return CompleteUploadSerializer
        return InitiateUploadSerializer

    def create(self, request) -> Response:
        """
        Initiate a multipart upload.

        POST /v1/files/uploads/
        {
            "file_name": "large-video.mp4",
            "file_size": 104857600,
            "file_content_type": "video/mp4",
            "num_parts": 20,
            "part_size": 5242880,
            "parent_id": "ab12"  // optional
        }

        Returns presigned URLs for each part.
        """
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        # Authorize before creating anything: add_<file> on the target when one is given
        # (mirroring fileAttachToTarget, so this endpoint can't bypass it), otherwise
        # add_<file> without an object, so the permission backend decides who may upload.
        parent_pk = serializer.validated_data.get("parent_id")
        if parent_pk:
            enforce_can_attach_to_parent(request.user, parent_pk)
        elif not request.user.has_perm(f"{file_app_label}.add_{file_model_name}"):
            raise PermissionDenied(_("You don't have permission to upload files."))

        try:
            # Get user's profile if available
            profile = request.user.current_profile

            file_obj, upload_data = self.upload_service.initiate_multipart_upload(
                user=request.user, profile=profile, **serializer.validated_data
            )

            # Prepare response
            response_data = {"file_obj": file_obj, **upload_data}
            if not request.user.is_authenticated:
                response_data["upload_token"] = AnonymousUploadToken.mint(file_obj)

            response_serializer = UploadResponseSerializer(response_data)
            return Response(response_serializer.data, status=status.HTTP_201_CREATED)

        except ValueError:
            logger.warning("Upload initiation rejected", exc_info=True)
            raise ValidationError([_("Invalid upload parameters.")]) from None
        except Exception:
            logger.exception("Failed to initiate upload")
            raise ValidationError([_("Failed to initiate upload.")]) from None

    @action(detail=True, methods=["post"])
    def complete(self, request, pk=None) -> Response:
        """
        Complete a multipart upload.

        POST /v1/files/uploads/{id}/complete
        {
            "parts": [
                {"part_number": 1, "etag": "abc123..."},
                {"part_number": 2, "etag": "def456..."},
                ...
            ]
        }
        """
        file_obj = self.get_object()
        bind_upload_tokens(request.user, request.META.get(AnonymousUploadToken.HEADER))

        # Check permission (owner or has change_file permission)
        if not request.user.has_perm(f"{file_app_label}.change_{file_model_name}", file_obj):
            return Response(
                {"error": _("You don't have permission to complete this upload")},
                status=status.HTTP_403_FORBIDDEN,
            )

        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        try:
            completed_file = self.upload_service.complete_multipart_upload(
                file_id=file_obj.id, parts=serializer.validated_data["parts"]
            )

            from ..files.serializers import FileSerializer

            return Response(
                FileSerializer(completed_file, context={"request": request}).data,
                status=status.HTTP_200_OK,
            )

        except ValueError:
            logger.warning("Upload completion rejected", exc_info=True)
            raise ValidationError([_("Invalid or incomplete upload parts.")]) from None
        except Exception:
            logger.exception("Failed to complete upload")
            raise ValidationError([_("Failed to complete upload.")]) from None

    def destroy(self, request, pk=None) -> Response:
        """
        Abort a multipart upload.

        DELETE /v1/files/uploads/{id}
        """
        file_obj = self.get_object()
        bind_upload_tokens(request.user, request.META.get(AnonymousUploadToken.HEADER))

        # Check permission (owner or has delete_file permission)
        if not request.user.has_perm(f"{file_app_label}.delete_{file_model_name}", file_obj):
            return Response(
                {"error": _("You don't have permission to abort this upload")},
                status=status.HTTP_403_FORBIDDEN,
            )

        try:
            self.upload_service.abort_multipart_upload(file_obj.id)
            return Response(status=status.HTTP_204_NO_CONTENT)

        except ValueError:
            logger.warning("Upload abort rejected", exc_info=True)
            raise ValidationError(
                [_("Only an upload that hasn't completed can be aborted.")]
            ) from None
        except Exception:
            logger.exception("Failed to abort upload")
            raise ValidationError([_("Failed to abort upload.")]) from None

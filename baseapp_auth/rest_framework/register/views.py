from typing import TYPE_CHECKING

from rest_framework import status, viewsets
from rest_framework.response import Response

if TYPE_CHECKING:
    from django.contrib.auth.models import AbstractBaseUser

from baseapp_auth.emails import send_welcome_email

from ..deprecation import warn_deprecated_endpoint
from ..users.serializers import UserSerializer
from .serializers import RegisterSerializer


class RegisterViewSet(viewsets.GenericViewSet):
    """
    DEPRECATED: Use /v1/_allauth/app/v1/auth/signup instead.
    """

    serializer_class = RegisterSerializer
    permission_classes = ()

    def create(self, request, *args, **kwargs) -> Response:
        warn_deprecated_endpoint(
            "The /v1/register endpoint is deprecated. Use /v1/_allauth/app/v1/auth/signup instead."
        )
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        user = self.perform_create(serializer)
        return Response(
            UserSerializer(user, context={"request": request}).data,
            status=status.HTTP_201_CREATED,
        )

    def perform_create(self, serializer) -> "AbstractBaseUser":
        user = serializer.save()
        send_welcome_email(user)
        return user

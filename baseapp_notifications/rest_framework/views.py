from django.db import transaction
from push_notifications.models import APNSDevice, GCMDevice
from rest_framework import permissions, status, views
from rest_framework.response import Response

from .serializers import (
    PLATFORM_IOS,
    PushDeviceResponseSerializer,
    PushDeviceSerializer,
)


class PushDeviceView(views.APIView):
    """Register (upsert) a native push token for the authenticated user."""

    permission_classes = [permissions.IsAuthenticated]
    serializer_class = PushDeviceSerializer

    def post(self, request, *args, **kwargs) -> Response:
        serializer = PushDeviceSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        platform = data["platform"]
        registration_id = data["registration_id"]

        if platform == PLATFORM_IOS:
            model, extra = APNSDevice, {}
        else:
            model, extra = GCMDevice, {"cloud_message_type": "FCM"}

        with transaction.atomic():
            # registration_id is not guaranteed unique at the DB level (library default), so
            # collapse any pre-existing duplicates into a single row.
            devices = list(
                model.objects.select_for_update().filter(registration_id=registration_id)
            )
            device = devices[0] if devices else model(registration_id=registration_id)
            for duplicate in devices[1:]:
                duplicate.delete()
            device.user = request.user
            device.active = True
            device.name = data["name"] or device.name
            for field, value in extra.items():
                setattr(device, field, value)
            device.save()

        return Response(
            PushDeviceResponseSerializer(
                {"registration_id": registration_id, "platform": platform, "active": True}
            ).data,
            status=status.HTTP_200_OK,
        )


class PushDeviceDetailView(views.APIView):
    permission_classes = [permissions.IsAuthenticated]

    def delete(self, request, registration_id, *args, **kwargs) -> Response:
        """Idempotent: always 204, only touches rows owned by the requesting user."""
        for model in (APNSDevice, GCMDevice):
            model.objects.filter(registration_id=registration_id, user=request.user).delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

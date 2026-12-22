from rest_framework import serializers

PLATFORM_IOS = "ios"
PLATFORM_ANDROID = "android"
PLATFORM_CHOICES = [PLATFORM_IOS, PLATFORM_ANDROID]


class PushDeviceSerializer(serializers.Serializer):
    platform = serializers.ChoiceField(choices=PLATFORM_CHOICES)
    registration_id = serializers.CharField(max_length=255)
    name = serializers.CharField(max_length=255, required=False, allow_blank=True, default="")


class PushDeviceResponseSerializer(serializers.Serializer):
    registration_id = serializers.CharField()
    platform = serializers.ChoiceField(choices=PLATFORM_CHOICES)
    active = serializers.BooleanField()

from typing import Any

import pytest
from django.test import override_settings
from rest_framework import serializers

from baseapp_core.rest_framework.fields import PublicIdRelatedField
from baseapp_core.rest_framework.serializers import ModelSerializer
from testproject.testapp.models import DummyPublicIdChildModel
from testproject.testapp.tests.factories import (
    DummyLegacyModelFactory,
    DummyPublicIdChildModelFactory,
    DummyPublicIdModelFactory,
)

pytestmark = pytest.mark.django_db


class AutoChildSerializer(ModelSerializer):
    class Meta:
        model = DummyPublicIdChildModel
        fields = ("id", "name", "parent", "legacy", "tags")


class TestModelSerializerRelatedFields:
    def test_foreign_keys_stay_pks_by_default(self) -> None:
        child = DummyPublicIdChildModelFactory()
        fields = AutoChildSerializer().fields
        assert type(fields["parent"]) is serializers.PrimaryKeyRelatedField
        data = AutoChildSerializer(child).data
        assert data["id"] == str(child.public_id)
        assert data["parent"] == child.parent.pk

    @override_settings(BASEAPP_REST_PUBLIC_ID_RELATED_FIELDS=True)
    def test_foreign_keys_use_public_ids_when_enabled(self) -> None:
        legacy = DummyLegacyModelFactory()
        child = DummyPublicIdChildModelFactory(legacy=legacy)
        tag = DummyPublicIdModelFactory()
        child.tags.add(tag)

        fields = AutoChildSerializer().fields
        assert isinstance(fields["parent"], PublicIdRelatedField)
        assert isinstance(fields["tags"].child_relation, PublicIdRelatedField)
        assert type(fields["legacy"]) is serializers.PrimaryKeyRelatedField

        data = AutoChildSerializer(child).data
        assert data["parent"] == str(child.parent.public_id)
        assert data["tags"] == [str(tag.public_id)]
        assert data["legacy"] == legacy.pk

        new_parent = DummyPublicIdModelFactory()
        serializer = AutoChildSerializer(
            child, data={"parent": str(new_parent.public_id)}, partial=True
        )
        assert serializer.is_valid(), serializer.errors
        assert serializer.save().parent == new_parent

    @override_settings(BASEAPP_REST_PUBLIC_ID_RELATED_FIELDS=True)
    def test_keeps_the_projects_related_field(self) -> None:
        class ProjectRelatedField(serializers.PrimaryKeyRelatedField):
            pass

        class ProjectSerializer(AutoChildSerializer):
            serializer_related_field = ProjectRelatedField

        fields = ProjectSerializer().fields
        assert type(fields["parent"]) is ProjectRelatedField
        assert type(fields["tags"].child_relation) is ProjectRelatedField

    @override_settings(BASEAPP_REST_PUBLIC_ID_RELATED_FIELDS=True)
    def test_keeps_a_field_with_an_explicit_pk_field(self) -> None:
        class PkFieldSerializer(ModelSerializer):
            class Meta:
                model = DummyPublicIdChildModel
                fields = ("parent", "before", "tags")
                extra_kwargs = {
                    "parent": {"pk_field": serializers.CharField()},
                    "before": {
                        "source": "previous",
                        "read_only": True,
                        "pk_field": serializers.CharField(),
                    },
                }

        child = DummyPublicIdChildModelFactory(previous=DummyPublicIdChildModelFactory())
        tag = DummyPublicIdModelFactory()
        child.tags.add(tag)

        assert PkFieldSerializer(child).data == {
            "parent": str(child.parent_id),
            "before": str(child.previous_id),
            "tags": [str(tag.public_id)],
        }

    @override_settings(BASEAPP_REST_PUBLIC_ID_RELATED_FIELDS=True)
    def test_keeps_an_explicit_pk_field_from_get_extra_kwargs(self) -> None:
        class PkFieldSerializer(AutoChildSerializer):
            def get_extra_kwargs(self) -> dict[str, dict[str, Any]]:
                return {
                    **super().get_extra_kwargs(),
                    "parent": {"pk_field": serializers.CharField()},
                }

        child = DummyPublicIdChildModelFactory()
        assert PkFieldSerializer(child).data["parent"] == str(child.parent_id)

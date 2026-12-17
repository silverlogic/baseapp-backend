import uuid

import django_filters
import pytest
from django.http import QueryDict
from django.test import override_settings

from baseapp_core.rest_framework.filters import PublicIdFilter, PublicIdMultipleFilter
from testproject.testapp.models import (
    DummyPublicIdChildModel,
    DummyPublicIdModel,
    DummyToFieldChildModel,
    DummyUUIDModel,
)
from testproject.testapp.tests.factories import (
    DummyLegacyModelFactory,
    DummyPublicIdChildModelFactory,
    DummyPublicIdCodeModelFactory,
    DummyToFieldChildModelFactory,
    DummyUUIDModelFactory,
)

pytestmark = pytest.mark.django_db


class ChildFilterSet(django_filters.FilterSet):
    id = PublicIdFilter()
    parent = PublicIdFilter()
    parents = PublicIdMultipleFilter(field_name="parent")
    previous_parent = PublicIdFilter(field_name="previous__parent")
    tag = PublicIdFilter(field_name="tags", model=DummyPublicIdModel, distinct=True)
    legacy = PublicIdFilter()
    legacies = PublicIdMultipleFilter(field_name="legacy")
    not_parent = PublicIdFilter(field_name="parent", exclude=True)
    pk = PublicIdFilter(field_name="pk")
    parent_pk = PublicIdFilter(field_name="parent__pk")

    class Meta:
        model = DummyPublicIdChildModel
        fields = []


def filter_children(
    params: dict,
) -> tuple[ChildFilterSet, list[DummyPublicIdChildModel] | None]:
    filterset = ChildFilterSet(params, queryset=DummyPublicIdChildModel.objects.order_by("pk"))
    return filterset, (list(filterset.qs) if filterset.is_valid() else None)


class TestPublicIdFilters:
    def test_filters_by_public_id(self) -> None:
        child, other = DummyPublicIdChildModelFactory.create_batch(2)
        next_child = DummyPublicIdChildModelFactory(previous=child)
        child.tags.add(other.parent)

        assert filter_children({"parent": str(child.parent.public_id)})[1] == [child]
        assert filter_children({"id": str(other.public_id)})[1] == [other]
        assert filter_children({"previous_parent": str(child.parent.public_id)})[1] == [next_child]
        assert filter_children({"tag": str(other.parent.public_id)})[1] == [child]

    def test_multiple_filter(self) -> None:
        first, second, _third = DummyPublicIdChildModelFactory.create_batch(3)
        ids = [str(first.parent.public_id), str(second.parent.public_id)]

        repeated = QueryDict(f"parents={ids[0]}&parents={ids[1]}")
        csv = QueryDict(f"parents={ids[0]},{ids[1]}")
        assert filter_children(repeated)[1] == [first, second]
        assert filter_children(csv)[1] == [first, second]
        assert filter_children(QueryDict("parents="))[1] is not None

    def test_accepts_pks_by_default(self) -> None:
        child = DummyPublicIdChildModelFactory()
        legacy = DummyLegacyModelFactory()
        child.legacy = legacy
        child.save()
        assert filter_children({"parent": str(child.parent.pk)})[1] == [child]
        assert filter_children({"legacy": str(legacy.pk)})[1] == [child]

    @override_settings(BASEAPP_PUBLIC_ID_ALLOW_PK_LOOKUP=False)
    def test_rejects_pks_when_disabled(self) -> None:
        child = DummyPublicIdChildModelFactory()
        filterset, rows = filter_children({"parent": str(child.parent.pk)})
        assert rows is None
        assert "parent" in filterset.errors

    @pytest.mark.parametrize("name", ["parent", "parents", "legacy", "legacies"])
    @pytest.mark.parametrize("value", ["abc", str(uuid.uuid1()), "12abc", "9" * 5000])
    def test_rejects_invalid_values(self, name: str, value: str) -> None:
        filterset, rows = filter_children({name: value})
        assert rows is None
        assert set(filterset.errors) == {name}

    @pytest.mark.parametrize("name", ["parent", "parents", "legacy", "legacies", "id"])
    def test_out_of_range_pk_matches_nothing(self, name: str) -> None:
        DummyPublicIdChildModelFactory(legacy=DummyLegacyModelFactory())
        assert filter_children({name: "9" * 25})[1] == []

    def test_pk_alias(self) -> None:
        child, _other = DummyPublicIdChildModelFactory.create_batch(2)
        assert filter_children({"pk": str(child.public_id)})[1] == [child]
        assert filter_children({"parent_pk": str(child.parent.public_id)})[1] == [child]

    @pytest.mark.parametrize("name", ["parent", "parents"])
    def test_foreign_key_with_to_field(self, name: str) -> None:
        class ToFieldFilterSet(django_filters.FilterSet):
            parent = PublicIdFilter()
            parents = PublicIdMultipleFilter(field_name="parent")

            class Meta:
                model = DummyToFieldChildModel
                fields = []

        parent = DummyPublicIdCodeModelFactory()
        # `other`'s code is `parent`'s pk, so comparing the stored code would match `other`'s row.
        other = DummyPublicIdCodeModelFactory(code=parent.pk)
        child = DummyToFieldChildModelFactory(parent=parent)
        DummyToFieldChildModelFactory(parent=other)

        filterset = ToFieldFilterSet(
            {name: str(parent.public_id)}, queryset=DummyToFieldChildModel.objects.all()
        )
        assert filterset.is_valid(), filterset.errors
        assert list(filterset.qs) == [child]

    def test_foreign_key_filter_adds_no_join(self) -> None:
        child = DummyPublicIdChildModelFactory()
        filterset = ChildFilterSet(
            {"parent": str(child.parent.public_id)},
            queryset=DummyPublicIdChildModel.objects.all(),
        )
        assert "JOIN" not in str(filterset.qs.query)

    def test_uuid_primary_key(self) -> None:
        class UUIDFilterSet(django_filters.FilterSet):
            id = PublicIdFilter()

            class Meta:
                model = DummyUUIDModel
                fields = []

        row, _other = DummyUUIDModelFactory.create_batch(2)
        queryset = DummyUUIDModel.objects.all()
        assert list(UUIDFilterSet({"id": str(row.pk)}, queryset=queryset).qs) == [row]
        assert not UUIDFilterSet({"id": "12"}, queryset=queryset).is_valid()

    def test_unknown_and_foreign_public_ids_match_nothing(self) -> None:
        # The same answer as for an existing id outside the queryset, so the filter does not
        # tell whether an id exists.
        child = DummyPublicIdChildModelFactory()
        for value in (str(uuid.uuid4()), str(child.public_id)):
            self.assert_matches_nothing(child, value)
        assert filter_children({"id": str(child.parent.public_id)})[1] == []

    def assert_matches_nothing(self, child: DummyPublicIdChildModel, unknown: str) -> None:
        assert filter_children({"parent": unknown})[1] == []
        assert filter_children({"parents": unknown})[1] == []
        assert filter_children({"parents": f"{unknown},{child.parent.public_id}"})[1] == [child]
        assert filter_children({"not_parent": unknown})[1] == [child]
        assert filter_children({"not_parent": str(child.parent.public_id)})[1] == []

    def test_empty_value_does_not_filter(self) -> None:
        DummyPublicIdChildModelFactory.create_batch(2)
        assert len(filter_children({"parent": ""})[1]) == 2

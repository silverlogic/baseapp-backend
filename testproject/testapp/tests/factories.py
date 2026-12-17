import factory

from testproject.testapp.models import (
    DummyLegacyModel,
    DummyLegacyWithPkModel,
    DummyPublicIdChildModel,
    DummyPublicIdCodeModel,
    DummyPublicIdModel,
    DummyToFieldChildModel,
    DummyUUIDModel,
)


class DummyPublicIdModelFactory(factory.django.DjangoModelFactory):
    name = factory.Faker("name")

    class Meta:
        model = DummyPublicIdModel


class DummyLegacyWithPkModelFactory(factory.django.DjangoModelFactory):
    name = factory.Faker("name")

    class Meta:
        model = DummyLegacyWithPkModel


class DummyLegacyModelFactory(factory.django.DjangoModelFactory):
    name = factory.Faker("name")

    class Meta:
        model = DummyLegacyModel


class DummyPublicIdChildModelFactory(factory.django.DjangoModelFactory):
    name = factory.Faker("name")
    parent = factory.SubFactory(DummyPublicIdModelFactory)

    class Meta:
        model = DummyPublicIdChildModel


class DummyPublicIdCodeModelFactory(factory.django.DjangoModelFactory):
    # Far from the pks, so a test that needs a code equal to a pk can pick it.
    code = factory.Sequence(lambda n: 1_000_000 + n)

    class Meta:
        model = DummyPublicIdCodeModel


class DummyToFieldChildModelFactory(factory.django.DjangoModelFactory):
    parent = factory.SubFactory(DummyPublicIdCodeModelFactory)

    class Meta:
        model = DummyToFieldChildModel


class DummyUUIDModelFactory(factory.django.DjangoModelFactory):
    name = factory.Faker("name")

    class Meta:
        model = DummyUUIDModel

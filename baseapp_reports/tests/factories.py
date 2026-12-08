import factory
import swapper
from django.contrib.contenttypes.models import ContentType

from baseapp_core.models import DocumentId
from baseapp_core.tests.factories import UserFactory

Report = swapper.load_model("baseapp_reports", "Report")
ReportType = swapper.load_model("baseapp_reports", "ReportType")


class ReportTypeFactory(factory.django.DjangoModelFactory):
    key = factory.Sequence(lambda n: f"report_type_{n}")
    label = factory.Faker("word")

    class Meta:
        model = ReportType

    @classmethod
    def _adjust_kwargs(cls, **kwargs) -> dict:
        # `label` is a TranslatedField, which `Model.__init__` doesn't accept: store it in
        # the first language's column, the one the other languages fall back to.
        label = kwargs.pop("label", None)
        if label is not None:
            kwargs.setdefault(ReportType.label.fields[0], label)
        return kwargs

    @factory.post_generation
    def set_content_types(self, create, extracted, **kwargs) -> None:
        if not create:
            return
        if extracted:
            self.content_types.set([ContentType.objects.get_for_model(extracted)])


class AbstractReportFactory(factory.django.DjangoModelFactory):
    user = factory.SubFactory(UserFactory)
    report_type = factory.SubFactory(ReportTypeFactory)
    target_document = factory.LazyAttribute(lambda o: DocumentId.get_or_create_for_object(o.target))

    class Meta:
        exclude = ["target"]
        abstract = True


class ReportFactory(AbstractReportFactory):
    class Meta:
        model = Report

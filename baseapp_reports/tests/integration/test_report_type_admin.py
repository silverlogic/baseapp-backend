import pytest
import swapper
from django.contrib.admin.widgets import FilteredSelectMultiple
from django.contrib.auth import get_user_model
from django.test import Client
from django.urls import reverse

from ..factories import ReportTypeFactory

ReportType = swapper.load_model("baseapp_reports", "ReportType")
User = get_user_model()

pytestmark = pytest.mark.django_db


@pytest.fixture
def superuser_client() -> Client:
    client = Client()
    client.force_login(
        User.objects.create_superuser(email="admin@example.com", password="pass1234")
    )
    return client


def test_report_type_change_form_lists_the_chosen_content_types(superuser_client: Client) -> None:
    """The admin theme draws a plain multi-select with no highlight on the selected options, so
    `content_types` has to use the available/chosen picker to show what a type applies to."""
    report_type = ReportTypeFactory(set_content_types=User)
    opts = ReportType._meta

    response = superuser_client.get(
        reverse(f"admin:{opts.app_label}_{opts.model_name}_change", args=[report_type.pk])
    )

    assert response.status_code == 200
    field = response.context["adminform"].form.fields["content_types"]
    assert isinstance(field.widget.widget, FilteredSelectMultiple)
    assert list(response.context["adminform"].form["content_types"].value()) == list(
        report_type.content_types.values_list("pk", flat=True)
    )

from types import SimpleNamespace

import pytest
import swapper
from django.apps import apps
from django.utils import translation

from baseapp_reports.migration_helpers.seed_default_report_types_helper import (
    _label_values,
    seed_default_report_types,
    translate_default_report_type_labels,
)

from .factories import ReportTypeFactory

ReportType = swapper.load_model("baseapp_reports", "ReportType")

pytestmark = pytest.mark.django_db

REPORT_TYPE_LABELS_QUERY = """
query ReportTypeLabels {
    allReportTypes(topLevelOnly: true) {
        edges {
            node {
                key
                label
            }
        }
    }
}
"""


def _labels(graphql_client, language=None) -> dict[str, str]:
    headers = {"HTTP_ACCEPT_LANGUAGE": language} if language else None
    response = graphql_client(REPORT_TYPE_LABELS_QUERY, headers=headers)
    content = response.json()
    assert "errors" not in content, content
    return {
        edge["node"]["key"]: edge["node"]["label"]
        for edge in content["data"]["allReportTypes"]["edges"]
    }


def test_migrations_translate_the_seeded_report_types() -> None:
    # The testproject seeds English labels, then turns `label` into translated columns.
    scam = ReportType.objects.get(key="scam")
    assert (scam.label_en, scam.label_es, scam.label_pt) == (
        "Scam or fraud",
        "Estafa o fraude",
        "Golpe ou fraude",
    )
    pornography = ReportType.objects.get(key="pornography")
    assert (pornography.label_es, pornography.label_pt) == ("Pornografía", "Pornografia")


@pytest.mark.parametrize(
    "language, expected",
    [
        (None, "Inappropriate"),
        ("en", "Inappropriate"),
        ("es", "Inapropiado"),
        ("pt", "Inapropriado"),
        ("pt-BR", "Inapropriado"),
        ("fr", "Inappropriate"),
    ],
)
def test_graphql_label_follows_accept_language(graphql_client, language, expected) -> None:
    assert _labels(graphql_client, language)["inappropriate"] == expected


def test_graphql_label_falls_back_to_the_first_language(graphql_client) -> None:
    ReportTypeFactory(key="english_only", label="English only")

    assert _labels(graphql_client, "es")["english_only"] == "English only"


def test_label_reads_the_active_language() -> None:
    other = ReportType.objects.get(key="other")

    with translation.override("es"):
        assert other.label == "Otro"
        assert str(other) == "Otro"
    with translation.override("pt"):
        assert other.label == "Outro"


def test_seed_writes_every_language() -> None:
    ReportType.objects.all().delete()

    seed_default_report_types(apps, None)

    violence = ReportType.objects.get(key="violence")
    assert violence.label_en == "Violence, hate or exploitation"
    assert violence.label_es == "Violencia, odio o explotación"
    assert violence.label_pt == "Violência, ódio ou exploração"
    child_abuse = ReportType.objects.get(key="childAbuse")
    assert child_abuse.parent_type.key == "adult_content"
    assert child_abuse.label_es == "Abuso infantil"


def test_translate_fills_rows_that_only_have_the_stock_english_label() -> None:
    # A database seeded before the change: the English label sits in the first column.
    ReportType.objects.filter(key="spam").update(label_es="", label_pt="")
    ReportType.objects.filter(key="fake").update(label_en="Fake", label_es="", label_pt="Fake")

    translate_default_report_type_labels(apps, None)

    spam = ReportType.objects.get(key="spam")
    assert (spam.label_en, spam.label_es, spam.label_pt) == ("Spam", "Spam", "Spam")
    fake = ReportType.objects.get(key="fake")
    assert (fake.label_en, fake.label_es, fake.label_pt) == ("Fake", "Falso", "Falso")


def test_translate_keeps_labels_an_admin_changed() -> None:
    ReportType.objects.filter(key="spam").update(label_en="Junk", label_es="", label_pt="")
    ReportType.objects.filter(key="fake").update(label_es="Mentira")
    ReportType.objects.filter(key="other").delete()

    translate_default_report_type_labels(apps, None)

    spam = ReportType.objects.get(key="spam")
    assert (spam.label_en, spam.label_es, spam.label_pt) == ("Junk", "", "")
    with translation.override("es"):
        assert spam.label == "Junk"
    assert ReportType.objects.get(key="fake").label_es == "Mentira"
    assert not ReportType.objects.filter(key="other").exists()


def test_label_values_for_a_model_state_before_translated_labels() -> None:
    # Migrations that seed before `label` became a TranslatedField see a single column.
    historical = SimpleNamespace(
        _meta=SimpleNamespace(
            get_fields=lambda: [SimpleNamespace(name="key"), SimpleNamespace(name="label")]
        )
    )

    assert _label_values(historical, "Scam or fraud") == {"label": "Scam or fraud"}
    assert _label_values(ReportType, "Scam or fraud") == {
        "label_en": "Scam or fraud",
        "label_es": "Estafa o fraude",
        "label_pt": "Golpe ou fraude",
    }

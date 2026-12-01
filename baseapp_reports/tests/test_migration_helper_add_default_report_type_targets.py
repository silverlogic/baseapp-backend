import pytest
import swapper
from django.apps import apps
from django.contrib.contenttypes.models import ContentType

from baseapp_reports.migration_helpers.seed_default_report_types_helper import (
    add_default_report_type_targets,
)

Comment = swapper.load_model("baseapp_comments", "Comment")
Profile = swapper.load_model("baseapp_profiles", "Profile")
ReportType = swapper.load_model("baseapp_reports", "ReportType")

pytestmark = pytest.mark.django_db

COMMENT_TARGET = {"comment": (Comment._meta.app_label, Comment._meta.object_name)}


def _content_types(key) -> set[ContentType]:
    return set(ReportType.objects.get(key=key).content_types.all())


def test_adds_comment_content_type_without_dropping_existing_ones() -> None:
    comment_ct = ContentType.objects.get_for_model(Comment)
    profile_ct = ContentType.objects.get_for_model(Profile)
    other = ReportType.objects.get(key="other")
    other.content_types.set([profile_ct])
    ReportType.objects.get(key="spam").content_types.clear()

    add_default_report_type_targets(apps, None, content_type_targets=COMMENT_TARGET)

    assert _content_types("other") == {profile_ct, comment_ct}
    assert comment_ct in _content_types("spam")
    # Types the defaults don't offer for comments stay untouched.
    assert comment_ct not in _content_types("scam")


def test_keeps_labels_and_skips_missing_types() -> None:
    ReportType.objects.filter(key="spam").update(label_en="Junk")
    ReportType.objects.filter(key="fake").delete()

    add_default_report_type_targets(apps, None, content_type_targets=COMMENT_TARGET)

    assert ReportType.objects.get(key="spam").label == "Junk"
    assert not ReportType.objects.filter(key="fake").exists()


def test_is_a_no_op_for_apps_that_are_not_installed() -> None:
    before = {rt.key: _content_types(rt.key) for rt in ReportType.objects.all()}

    add_default_report_type_targets(
        apps, None, content_type_targets={"comment": ("not_an_app", "Comment")}
    )

    assert {rt.key: _content_types(rt.key) for rt in ReportType.objects.all()} == before


def test_custom_type_specs() -> None:
    comment_ct = ContentType.objects.get_for_model(Comment)
    custom = ReportType.objects.create(key="custom", label_en="Custom")

    add_default_report_type_targets(
        apps,
        None,
        content_type_targets=COMMENT_TARGET,
        base_types=[{"key": "custom", "label": "Custom", "targets": ["comment"]}],
        adult_content_subtypes=[{"key": "missing", "label": "Missing", "targets": ["comment"]}],
    )

    assert set(custom.content_types.all()) == {comment_ct}

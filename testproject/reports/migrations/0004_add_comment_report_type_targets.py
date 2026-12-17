from django.db import migrations

from baseapp_reports.migration_helpers.seed_default_report_types_helper import (
    add_default_report_type_targets,
)


def forwards(apps, schema_editor):
    # 0002 seeded the default report types before `comments.Comment` was part of the
    # migration state, so the comment report types were left without a content type.
    add_default_report_type_targets(
        apps,
        schema_editor,
        content_type_targets={"comment": ("comments", "Comment")},
    )


class Migration(migrations.Migration):
    dependencies = [
        ("comments", "0003_alter_comment_language_alter_commentevent_language"),
        ("reports", "0003_alter_report_options_alter_reporttype_options_and_more"),
    ]

    operations = [
        migrations.RunPython(forwards, migrations.RunPython.noop),
    ]

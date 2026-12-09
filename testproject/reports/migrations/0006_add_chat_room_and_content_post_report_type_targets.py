from django.db import migrations

from baseapp_reports.migration_helpers.seed_default_report_types_helper import (
    add_default_report_type_targets,
)


def forwards(apps, schema_editor):
    # Chat rooms and content posts became reportable after the default report types were
    # seeded, so attach their content types to the existing defaults. Labels (and their
    # translations) are already in place; only the targets are added.
    add_default_report_type_targets(
        apps,
        schema_editor,
        content_type_targets={
            "chat_room": ("social_chats", "ChatRoom"),
            "content_post": ("content_feed", "ContentPost"),
        },
    )


class Migration(migrations.Migration):
    dependencies = [
        ("content_feed", "0003_alter_contentpost_options_and_more"),
        ("reports", "0005_translate_reporttype_label"),
        ("social_chats", "0003_alter_chatroom_options_and_more"),
    ]

    operations = [
        migrations.RunPython(forwards, migrations.RunPython.noop),
    ]

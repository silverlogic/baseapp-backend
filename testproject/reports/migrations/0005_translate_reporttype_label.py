from django.db import migrations, models

from baseapp_reports.migration_helpers.seed_default_report_types_helper import (
    translate_default_report_type_labels,
)


class Migration(migrations.Migration):
    dependencies = [
        ("reports", "0004_add_comment_report_type_targets"),
    ]

    operations = [
        # `label` becomes a TranslatedField: the existing column keeps its data as the
        # first language's column, and the other languages start empty.
        migrations.RenameField(
            model_name="reporttype",
            old_name="label",
            new_name="label_en",
        ),
        migrations.AlterField(
            model_name="reporttype",
            name="label_en",
            field=models.CharField(max_length=255, verbose_name="label"),
        ),
        migrations.AddField(
            model_name="reporttype",
            name="label_es",
            field=models.CharField(blank=True, default="", max_length=255, verbose_name="label"),
            preserve_default=False,
        ),
        migrations.AddField(
            model_name="reporttype",
            name="label_pt",
            field=models.CharField(blank=True, default="", max_length=255, verbose_name="label"),
            preserve_default=False,
        ),
        migrations.RunPython(translate_default_report_type_labels, migrations.RunPython.noop),
    ]

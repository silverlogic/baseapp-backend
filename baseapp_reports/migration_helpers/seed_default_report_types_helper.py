"""
Reusable migration helper to seed default `ReportType` rows.

Reports does not depend on any other baseapp app, so the default `ReportType`
content-type wiring is intentionally optional: pass the consumer apps that are
actually installed and the helper looks up their content types via Django's
historical `apps.get_model`. Apps that aren't installed are silently skipped.

How to use in a project migration
---------------------------------
1. Make sure your migration depends on the migration that creates `ReportType`
   in your project / testproject.
2. Add a `RunPython` operation that calls `seed_default_report_types(...)`,
   passing whichever `content_type_targets` are relevant to your project.
3. Use `reverse_seed_default_report_types(...)` (or
   :func:`migrations.RunPython.noop`) as the reverse code.

Example:

    def forwards(apps, schema_editor):
        seed_default_report_types(
            apps,
            schema_editor,
            content_type_targets={
                "comment": ("baseapp_comments", "Comment"),
                "page": ("baseapp_pages", "Page"),
                "profile": ("baseapp_profiles", "Profile"),
                "chat_room": ("baseapp_chats", "ChatRoom"),
                "content_post": ("baseapp_content_feed", "ContentPost"),
            },
        )

Notes
-----
- Labels are translated: the English `label` in each spec is a msgid, and every
  `label_<language>` column the `ReportType` has gets `gettext(label)` in that language
  (from `baseapp_reports/locale`, or the project's own catalogs). A migration that runs
  before the translated label columns exist writes the plain `label` column instead.
- Pins every read/write to `schema_editor.connection.alias` so the `ReportType`
  upserts and the ContentType lookups all hit the same database — same pattern the
  baseapp_follows / baseapp_comments helpers use.
"""

from typing import TYPE_CHECKING

import pgtrigger
from django.conf import settings
from django.utils import translation
from django.utils.translation import gettext_noop
from translated_fields import to_attribute

from baseapp_core.swapper import get_apps_model

if TYPE_CHECKING:
    from django.db.models import Manager, Model, QuerySet

DEFAULT_REPORT_TYPES = [
    {
        "key": "spam",
        "label": gettext_noop("Spam"),
        "targets": ["comment", "chat_room", "content_post"],
    },
    {
        "key": "inappropriate",
        "label": gettext_noop("Inappropriate"),
        "targets": ["comment", "chat_room", "content_post"],
    },
    {"key": "fake", "label": gettext_noop("Fake"), "targets": ["comment", "content_post"]},
    {
        "key": "other",
        "label": gettext_noop("Other"),
        "targets": ["comment", "page", "profile", "chat_room", "content_post"],
    },
    {
        "key": "scam",
        "label": gettext_noop("Scam or fraud"),
        "targets": ["page", "profile", "chat_room", "content_post"],
    },
    {
        "key": "adult_content",
        "label": gettext_noop("Adult Content"),
        "targets": ["page", "profile", "content_post"],
    },
    {
        "key": "violence",
        "label": gettext_noop("Violence, hate or exploitation"),
        "targets": ["page", "profile", "chat_room", "content_post"],
    },
    {
        "key": "bulling",
        "label": gettext_noop("Bulling or unwanted contact"),
        "targets": ["page", "profile", "chat_room", "content_post"],
    },
]

DEFAULT_ADULT_CONTENT_SUBTYPES = [
    {
        "key": "pornography",
        "label": gettext_noop("Pornography"),
        "targets": ["page", "profile", "content_post"],
    },
    {
        "key": "childAbuse",
        "label": gettext_noop("Child abuse"),
        "targets": ["page", "profile", "content_post"],
    },
    {
        "key": "prostituition",
        "label": gettext_noop("Prostituition"),
        "targets": ["page", "profile", "content_post"],
    },
]


def _schema_alias(schema_editor) -> str | None:
    if schema_editor is not None and getattr(schema_editor, "connection", None) is not None:
        return schema_editor.connection.alias
    return None


def _alias_pinned_managers(schema_editor, *models) -> "tuple[Manager | QuerySet, ...]":
    alias = _schema_alias(schema_editor)
    if alias is None:
        return tuple(model.objects for model in models)
    return tuple(model.objects.using(alias) for model in models)


def _label_values(ReportType, label: str) -> dict[str, str]:
    """Column values for a default `label` msgid on this (historical) `ReportType`.

    Migrations that ran before the label became a `TranslatedField` still have a single
    `label` column; after that, there is one `label_<language>` column per language in
    `settings.LANGUAGES`, and each gets the label translated into its language.
    """
    field_names = {field.name for field in ReportType._meta.get_fields()}
    if "label" in field_names:
        return {"label": label}
    values = {}
    for language_code, _name in settings.LANGUAGES:
        column = to_attribute("label", language_code)
        if column in field_names:
            with translation.override(language_code):
                values[column] = translation.gettext(label)
    return values


def _get_report_type_uris(ReportType) -> list[str]:
    concrete_report_type = ReportType._meta.concrete_model
    report_type_uri = (
        f"{concrete_report_type._meta.app_label}.{concrete_report_type._meta.object_name}"
    )
    return [f"{report_type_uri}:insert_document_id", f"{report_type_uri}:delete_document_id"]


def _resolve_content_types(apps, ContentType, ct_qs, content_type_targets) -> "dict[str, Model]":
    """Resolve each alias to a `ContentType` row, alias-pinning the get_or_create so the
    lookup hits the same database the rest of the migration is running on."""
    resolved = {}
    for alias, (app_label, model_name) in content_type_targets.items():
        try:
            Model = get_apps_model(apps, app_label, model_name)
        except LookupError:
            continue
        opts = Model._meta
        ct, _ = ct_qs.get_or_create(app_label=opts.app_label, model=opts.model_name)
        resolved[alias] = ct
    return resolved


def seed_default_report_types(
    apps,
    schema_editor,
    *,
    content_type_targets=None,
    base_types=None,
    adult_content_subtypes=None,
) -> None:
    """
    Create default `ReportType` rows and (optionally) wire them up to existing
    project content types.

    `content_type_targets` maps an alias used in the type definitions
    (e.g. `"comment"`) to a `(app_label, model_name)` tuple. Aliases not
    present in the map (or whose app is not installed) are silently dropped from
    each type's `content_types` set.
    """
    ReportType = get_apps_model(apps, "baseapp_reports", "ReportType")
    ContentType = get_apps_model(apps, "contenttypes", "ContentType")
    rt_qs, ct_qs = _alias_pinned_managers(schema_editor, ReportType, ContentType)

    base_types = base_types or DEFAULT_REPORT_TYPES
    adult_content_subtypes = adult_content_subtypes or DEFAULT_ADULT_CONTENT_SUBTYPES

    resolved_cts = _resolve_content_types(apps, ContentType, ct_qs, content_type_targets or {})

    report_type_uris = _get_report_type_uris(ReportType)

    adult_content_type = None

    with pgtrigger.ignore(*report_type_uris):
        for spec in base_types:
            rt, _ = rt_qs.update_or_create(
                key=spec["key"],
                defaults=_label_values(ReportType, spec["label"]),
            )
            cts = [resolved_cts[a] for a in spec.get("targets", []) if a in resolved_cts]
            if cts:
                # m2m operations follow the parent's `_state.db`, which the alias-pinned
                # `update_or_create` above already set, so the through-table writes hit
                # the same alias.
                rt.content_types.set(cts)
            if spec["key"] == "adult_content":
                adult_content_type = rt

        for spec in adult_content_subtypes:
            rt, _ = rt_qs.update_or_create(
                key=spec["key"],
                defaults={
                    **_label_values(ReportType, spec["label"]),
                    "parent_type": adult_content_type,
                },
            )
            cts = [resolved_cts[a] for a in spec.get("targets", []) if a in resolved_cts]
            if cts:
                rt.content_types.set(cts)


def reverse_seed_default_report_types(apps, schema_editor) -> None:
    """Drop all `ReportType` rows."""
    ReportType = get_apps_model(apps, "baseapp_reports", "ReportType")
    (rt_qs,) = _alias_pinned_managers(schema_editor, ReportType)
    report_type_uris = _get_report_type_uris(ReportType)
    with pgtrigger.ignore(*report_type_uris):
        rt_qs.all().delete()


def add_default_report_type_targets(
    apps,
    schema_editor,
    *,
    content_type_targets,
    base_types=None,
    adult_content_subtypes=None,
) -> None:
    """
    Attach content types to the default `ReportType` rows that already exist, without
    touching their labels or the content types they already have.

    Use it when `seed_default_report_types` ran before a target app's models were part of
    the migration state, so that alias was silently dropped. Comments are the usual case:
    a reports migration that doesn't depend on the comments app can't see `Comment`, and
    `spam`, `inappropriate` and `fake` end up offered for nothing. Make the new migration
    depend on the target app's latest migration, then:

        def forwards(apps, schema_editor):
            add_default_report_type_targets(
                apps,
                schema_editor,
                content_type_targets={"comment": ("comments", "Comment")},
            )

    Report types an admin deleted or renamed (a different `key`) are left alone.
    """
    ReportType = get_apps_model(apps, "baseapp_reports", "ReportType")
    ContentType = get_apps_model(apps, "contenttypes", "ContentType")
    rt_qs, ct_qs = _alias_pinned_managers(schema_editor, ReportType, ContentType)

    resolved_cts = _resolve_content_types(apps, ContentType, ct_qs, content_type_targets)
    if not resolved_cts:
        return

    specs = [
        *(base_types or DEFAULT_REPORT_TYPES),
        *(adult_content_subtypes or DEFAULT_ADULT_CONTENT_SUBTYPES),
    ]
    for spec in specs:
        cts = [resolved_cts[a] for a in spec.get("targets", []) if a in resolved_cts]
        if not cts:
            continue
        report_type = rt_qs.filter(key=spec["key"]).first()
        if report_type is not None:
            report_type.content_types.add(*cts)


def translate_default_report_type_labels(
    apps,
    schema_editor,
    *,
    base_types=None,
    adult_content_subtypes=None,
) -> None:
    """
    Fill every `label_<language>` column of the default `ReportType` rows with the
    label's translation for that language.

    Use it in the migration that turns `label` into translated columns: rename `label`
    to the first language's column (`label_en` when `settings.LANGUAGES` starts with
    English), add the other columns with an empty default, then run this. Databases
    seeded before the change hold the English label in a single column, so without it
    every language would show English.

    Only rows whose non-empty label columns all still hold the stock English label are
    rewritten. A row an admin renamed or translated keeps its labels, and its empty
    columns fall back to the first language when read.
    """
    ReportType = get_apps_model(apps, "baseapp_reports", "ReportType")
    (rt_qs,) = _alias_pinned_managers(schema_editor, ReportType)
    report_type_uris = _get_report_type_uris(ReportType)

    specs = [
        *(base_types or DEFAULT_REPORT_TYPES),
        *(adult_content_subtypes or DEFAULT_ADULT_CONTENT_SUBTYPES),
    ]
    with pgtrigger.ignore(*report_type_uris):
        for spec in specs:
            report_type = rt_qs.filter(key=spec["key"]).first()
            if report_type is None:
                continue
            values = _label_values(ReportType, spec["label"])
            current = {getattr(report_type, column) for column in values}
            if current - {"", spec["label"]}:
                continue
            for column, value in values.items():
                setattr(report_type, column, value)
            report_type.save(update_fields=list(values))

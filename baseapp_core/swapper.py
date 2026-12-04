from typing import TYPE_CHECKING, Type

import swapper
from django.apps import apps as global_apps
from django.conf import settings
from django.db.models import Model

if TYPE_CHECKING:
    from django.apps.registry import Apps


def init_swapped_models(models: list[tuple[str, str]]) -> list[Type[Model]] | Type[Model]:
    """
    Initialize swapped models from a list of app_label and model_name tuples.
    This initilization was made to be used inside models.py files, when the app ready methods are not called yet.
    """
    swapped_models = []
    for app_label, model_name in models:
        swapped_models.append(
            swapper.load_model(app_label, model_name, required=True, require_ready=False)
        )
    if len(swapped_models) == 1:
        return swapped_models[0]
    return swapped_models


def get_apps_model(apps: "Apps", app_label: str, model: str) -> Type[Model]:
    """
    Useful specially during migrations when you want to get a model that might be swapped out.

    Since the app_label and model changes when you swap a model, you can't just use apps.get_model
    and when using swapper.load_model, it will fail on ForeignKey and other fields where the model
    class is checked if that instance is of correct model class.
    """
    swapped = swapper.is_swapped(app_label, model)
    if swapped:
        return apps.get_model(*swapper.split(swapped))
    return apps.get_model(app_label, model)


def get_swapped_models(app_label: str) -> dict[str, Type[Model]]:
    """
    The models of `app_label` that the project swapped out, keyed by their name in that app
    (lowercase), each mapped to the model that replaces it.

    Read from the `<APP_LABEL>_<MODEL>_MODEL` settings swapper uses: a package such as
    `baseapp_profiles` usually ships only abstract models, so the swapped-out model is not in
    the app registry. A setting whose model part holds an underscore names a longer app label
    (`BASEAPP_PROFILES_PROFILE_MODEL` is not app `baseapp`, model `profiles_profile`).
    """
    prefix = f"{app_label.upper()}_"
    suffix = "_MODEL"
    swapped = {}
    for setting in dir(settings):
        if not (setting.startswith(prefix) and setting.endswith(suffix)):
            continue
        model_name = setting[len(prefix) : -len(suffix)].lower()
        if not model_name or "_" in model_name:
            continue
        target = swapper.is_swapped(app_label, model_name)
        if not isinstance(target, str):
            continue
        try:
            swapped[model_name] = global_apps.get_model(target)
        except (LookupError, ValueError):
            continue
    return swapped


def get_swapped_permission(perm: str) -> str:
    """
    Name `perm` (`app_label.codename`) with the label of the model that replaces the one it
    belongs to, when the project swapped that model out; otherwise return `perm` unchanged.

    Shared code names a permission with BaseApp's own label
    (`baseapp_profiles.change_profileuserrole`), but a project that swaps `ProfileUserRole`
    into its own app holds that permission as `<its app>.change_<its model>`, so the BaseApp
    name never matches. This returns that same permission of the swapped model, never a
    different or wider one:

    - a default permission (`add`/`change`/`delete`/`view` + `_<model>`) takes the swapped
      model's app label and model name;
    - a permission the swapped model declares in `Meta.permissions` (`use_profile`) keeps its
      codename and takes the swapped model's app label.

    Anything else, including every permission of a model that is not swapped, is returned as
    is.
    """
    app_label, separator, codename = perm.partition(".")
    if not separator or not app_label or not codename:
        return perm

    swapped = get_swapped_models(app_label)
    for model_name, model in swapped.items():
        opts = model._meta
        for action in opts.default_permissions:
            if codename == f"{action}_{model_name}":
                return f"{opts.app_label}.{action}_{opts.model_name}"

    for model in swapped.values():
        opts = model._meta
        if codename in {declared for declared, _ in opts.permissions}:
            return f"{opts.app_label}.{codename}"

    return perm

import importlib
import pkgutil
from collections.abc import Iterable, Iterator
from contextlib import ExitStack, contextmanager
from functools import cache
from typing import Any
from unittest.mock import DEFAULT, Mock, patch

import stripe


def stripe_object(data: dict[str, Any]) -> stripe.StripeObject:
    """A real Stripe object built from ``data``, nested dicts included.

    Fakes should be the shape the pinned stripe library returns. Since stripe-python 15 a
    StripeObject is no longer a dict, so a plain-dict fake hides the code paths that would
    break on a real response (``.get()``, ``isinstance(x, dict)``, JSON rendering).
    """
    return stripe.StripeObject.construct_from(data, "sk_test_fake")


def stripe_list(items: Iterable[Any]) -> Mock:
    """Stand in for a Stripe ``ListObject``.

    The viewsets page through results with ``auto_paging_iter()`` while the
    serializers read ``.data``, so the stand-in has to answer both. A bare Mock
    auto-creates ``.data`` as another Mock, which fails only later, where the
    serializer tries to iterate it.
    """
    items = list(items)
    return Mock(data=items, auto_paging_iter=Mock(return_value=items))


@cache
def holdable_order_proxy() -> type:
    """A proxy of the test project's card hold target, defined once per test session: the
    test project ships none, and a proxy needs no table (nor a migration to test with)."""
    from testproject.testapp.models import HoldableOrder

    class HoldableOrderProxy(HoldableOrder):
        class Meta:
            proxy = True
            app_label = "testapp"

    return HoldableOrderProxy


def grant_card_hold_perm(user: Any, codename: str = "change_cardhold") -> Any:
    """Grant ``user`` a card hold model permission; returns the user reloaded (Django
    caches permissions on the user object)."""
    import swapper
    from django.contrib.auth.models import Permission
    from django.contrib.contenttypes.models import ContentType

    CardHold = swapper.load_model("baseapp_payments", "CardHold")
    user.user_permissions.add(
        Permission.objects.get(
            codename=codename, content_type=ContentType.objects.get_for_model(CardHold)
        )
    )
    return type(user).objects.get(pk=user.pk)


@contextmanager
def patch_holds(name: str, new: Any = DEFAULT, **kwargs: Any) -> Iterator[Any]:
    """Patch ``name`` everywhere the ``baseapp_payments.holds`` package looks it up.

    The holds code is split across modules that import each other's functions, so patching
    only the package root would miss the module that actually calls ``name``. This patches
    the package and every holds module that binds ``name`` with one shared replacement,
    which is yielded like ``patch()`` yields its mock.
    """
    from baseapp_payments import holds

    modules = [holds] + [
        importlib.import_module(f"{holds.__name__}.{info.name}")
        for info in pkgutil.iter_modules(holds.__path__)
    ]
    bound = [module for module in modules if name in vars(module)]
    if not bound:
        raise AttributeError(f"no baseapp_payments.holds module binds {name!r}")
    with ExitStack() as stack:
        first = stack.enter_context(patch.object(bound[0], name, new, **kwargs))
        for module in bound[1:]:
            stack.enter_context(patch.object(module, name, first))
        yield first

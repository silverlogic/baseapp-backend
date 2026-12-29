"""Holds and their targets: the registered adapter, locking a target and its hold, and
which holds and cards a target still needs."""

from typing import TYPE_CHECKING, Any

from django.contrib.contenttypes.models import ContentType
from django.db.models import Model, Q, Subquery

from ..hold_targets import (
    HoldTarget,
    get_targets,
    is_cancelled,
    is_card_released,
    target_for_content_type_id,
)
from ..utils import (
    Card,
)

if TYPE_CHECKING:
    from django.contrib.auth.base_user import AbstractBaseUser

    from ..models import AbstractCardHold
from .base import (
    _holds,
    logger,
)
from .pending import (
    release_on_commit,
)


def _card_of_hold(hold: "AbstractCardHold") -> Card:
    return Card(
        payment_method_id=hold.stripe_payment_method_id,
        brand=hold.card_brand,
        last4=hold.card_last4,
        exp_month=hold.card_exp_month,
        exp_year=hold.card_exp_year,
        funding=hold.card_funding,
        fingerprint=hold.card_fingerprint,
    )


def _registered(hold: "AbstractCardHold") -> tuple[type[Model], HoldTarget] | None:
    """The target model and adapter of a linked hold, or ``None`` (unlinked, or its
    target model is no longer registered)."""
    if hold.target_document_id is None:
        return None
    registered = target_for_content_type_id(hold.target_document.content_type_id)
    if registered is None:
        logger.error("Card hold %s backs an unregistered target", hold.pk)
    return registered


def _seen(card_hold_id: int, **filters: Any) -> "AbstractCardHold | None":
    """The hold, read without a lock, with its target document."""
    return (
        _holds()
        .objects.filter(pk=card_hold_id, **filters)
        .select_related("target_document")
        .first()
    )


def _lock_target_and_hold(
    seen: "AbstractCardHold", adapter: HoldTarget | None, **filters: Any
) -> tuple[Model | None, "AbstractCardHold | None"]:
    """Inside a transaction: lock ``seen``'s target (``None`` when gone), then the hold
    (``None`` when it no longer matches ``filters`` or changed target meanwhile)."""
    target = None
    if adapter is not None:
        target = adapter.lock(seen.target_document.object_id)
    hold = _holds().objects.select_for_update().filter(pk=seen.pk, **filters).first()
    if hold is not None and hold.target_document_id != seen.target_document_id:
        return target, None
    return target, hold


def _why_not_holdable(adapter: HoldTarget, target: Model | None) -> str | None:
    """The ``ReleaseReason`` for a target that must not get its hold any more (gone or
    cancelled, done with the card), ``""`` for one that just isn't holdable now
    (``filter_holdable``), ``None`` for one that is."""
    Reason = _holds().ReleaseReason
    if target is None or is_cancelled(adapter, target.pk):
        return Reason.CANCELLED
    if is_card_released(adapter, target.pk):
        return Reason.CARD_RELEASED
    one = adapter.model._default_manager.filter(pk=target.pk)
    if not adapter.filter_holdable(one).exists():
        return ""
    return None


def _registered_adapter(target: Model | None) -> HoldTarget | None:
    """The adapter of ``target``'s model, or ``None`` when there is no target or its model
    isn't registered."""
    if target is None:
        return None
    return get_targets().get(type(target)) or get_targets().get(type(target)._meta.concrete_model)


def open_hold_ids_for(target: Model) -> list[int]:
    """The ids of ``target``'s open holds, and of its scheduled ones."""
    if target.pk is None:
        return []
    return list(_holds().objects.for_target(target).releasable().values_list("pk", flat=True))


def release_target_holds_on_commit(target: Model) -> None:
    """Queue the release of ``target``'s open holds once the current change commits.

    Call it from every path that cancels a target. A target with no hold queues nothing.
    A scheduled hold is released too, with no Stripe call.
    """
    for hold_id in open_hold_ids_for(target):
        release_on_commit(hold_id)


def _active_targets_q() -> Q:
    """Holds on a registered target that is neither cancelled nor done with the card."""
    query = Q(pk__in=[])
    for model, adapter in get_targets().items():
        everything = model._default_manager.all()
        active = (
            model._default_manager.exclude(
                pk__in=Subquery(adapter.filter_cancelled(everything).values("pk"))
            )
            .exclude(pk__in=Subquery(adapter.filter_card_released(everything).values("pk")))
            .values("pk")
        )
        query |= Q(
            target_document__content_type=ContentType.objects.get_for_model(model),
            target_document__object_id__in=Subquery(active),
        )
    return query


def in_use_payment_method_ids(user: "AbstractBaseUser") -> set[str]:
    """Every PaymentMethod of this user that a hold still needs, in one query.

    In use: a hold, in any status, on a target that isn't cancelled and isn't done with
    the card; or a pending hold not linked yet, whatever its age (being placed). A
    project's card-removal path refuses to detach these.
    """
    CardHold = _holds()
    being_placed = Q(target_document__isnull=True, status=CardHold.Status.PENDING)
    return set(
        CardHold.objects.filter(customer=user)
        .filter(_active_targets_q() | being_placed)
        .exclude(stripe_payment_method_id="")
        .values_list("stripe_payment_method_id", flat=True)
    )


def card_in_use(user: "AbstractBaseUser", payment_method_id: str) -> bool:
    return payment_method_id in in_use_payment_method_ids(user)


def payment_method_in_use(payment_method_id: str) -> bool:
    """Whether any hold still needs this PaymentMethod, whoever placed it (the rule of
    :func:`in_use_payment_method_ids`). A PaymentMethod belongs to one Stripe customer, so
    the id alone says whose it is: the payment-methods route refuses to detach it."""
    CardHold = _holds()
    being_placed = Q(target_document__isnull=True, status=CardHold.Status.PENDING)
    return (
        CardHold.objects.filter(stripe_payment_method_id=payment_method_id)
        .filter(_active_targets_q() | being_placed)
        .exists()
    )

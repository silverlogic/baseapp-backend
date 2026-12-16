"""Recording a hold before it is linked: the ``pending`` rows of a placement in flight,
and abandoning them."""

import uuid
from typing import TYPE_CHECKING, Any

from django.db import IntegrityError, transaction
from django.utils import timezone

from ..signals import (
    card_hold_released,
    send_on_commit,
)
from ..utils import (
    Card,
    cancel_payment_intent_quietly,
    card_of,
    stripe_field,
    stripe_id,
)

if TYPE_CHECKING:
    from django.contrib.auth.base_user import AbstractBaseUser

    from ..models import AbstractCardHold
from .base import (
    PLACEMENT_KEY_TTL,
    _holds,
    logger,
)
from .stripe_api import (
    idempotency_key,
)


def _card_fields(card: Card) -> dict[str, Any]:
    return {
        "stripe_payment_method_id": card.payment_method_id,
        "card_brand": card.brand,
        "card_last4": card.last4,
        "card_exp_month": card.exp_month,
        "card_exp_year": card.exp_year,
        "card_funding": card.funding,
        "card_fingerprint": card.fingerprint,
    }


def _intent_fields(
    *,
    user: "AbstractBaseUser",
    attempt_id: uuid.UUID | str,
    stripe_customer_id: str,
    payment_intent: Any,
    payment_method: Any,
) -> dict[str, Any]:
    card = card_of(stripe_field(payment_intent, "payment_method") or payment_method)
    amount = stripe_field(payment_intent, "amount", 0) or 0
    return {
        "customer": user,
        "stripe_customer_id": stripe_customer_id or "",
        "attempt_id": attempt_id,
        "currency": stripe_field(payment_intent, "currency") or "usd",
        **_card_fields(card),
        "estimated_amount_cents": amount,
        "buffer_percent": 0,
        "amount_cents": amount,
    }


def record_pending_hold(
    *,
    user: "AbstractBaseUser",
    attempt_id: uuid.UUID | str,
    stripe_customer_id: str,
    payment_intent: Any,
    payment_method: Any = None,
) -> "AbstractCardHold":
    """The hold row of ``payment_intent``, created ``pending`` if it doesn't exist yet.

    Call it outside a transaction: the row is committed as soon as it is written, so the
    sweep can release it even if the request dies right after. An existing row is left
    as it is (it may already be linked, authorized or released). The card comes from
    the PaymentIntent's own PaymentMethod; ``payment_method`` is only the fallback. The
    amounts are provisional until the hold is linked.

    A PaymentIntent whose metadata names the row written before its create
    (``card_hold_id``, :func:`_begin_send`) is recorded on that row while it still waits
    for its answer; one a webhook recorded first is found by its id.
    """
    CardHold = _holds()
    payment_intent_id = stripe_id(payment_intent)
    existing = CardHold.objects.filter(stripe_payment_intent_id=payment_intent_id).first()
    if existing is not None:
        return existing
    fields = _intent_fields(
        user=user,
        attempt_id=attempt_id,
        stripe_customer_id=stripe_customer_id,
        payment_intent=payment_intent,
        payment_method=payment_method,
    )
    sending_id = str(stripe_field(stripe_field(payment_intent, "metadata"), "card_hold_id") or "")
    if sending_id.isdigit() and _attach_send(int(sending_id), payment_intent_id, fields):
        return CardHold.objects.get(pk=int(sending_id))
    hold, _created = CardHold.objects.get_or_create(
        stripe_payment_intent_id=payment_intent_id, defaults=fields
    )
    return hold


# Cleared once the outcome of a create is recorded, or when it is reconciled.
_CLEARED_SEND = {
    "placement_key": "",
    "placement_amount_cents": None,
    "placement_claimed_at": None,
    "placement_sent_at": None,
}


def _sending(CardHold: Any) -> Any:
    """Rows written before an on-session create whose answer isn't recorded yet."""
    return CardHold.objects.filter(
        status=CardHold.Status.PENDING,
        target_document__isnull=True,
        stripe_payment_intent_id__isnull=True,
    ).exclude(placement_key="")


def _attach_send(card_hold_id: int, payment_intent_id: str, fields: dict[str, Any]) -> bool:
    """Record ``payment_intent_id`` on the row written before its create, if that row
    still waits for it (a conditional UPDATE); whether it did. Card fields the
    PaymentIntent didn't carry keep what the row recorded at the send."""
    CardHold = _holds()
    changes = {key: value for key, value in fields.items() if key not in ("customer", "attempt_id")}
    if not changes.get("card_last4"):
        for key in _card_fields(Card(payment_method_id="")):
            changes.pop(key, None)
    return bool(
        _sending(CardHold)
        .filter(
            pk=card_hold_id,
            customer=fields["customer"],
            attempt_id=fields["attempt_id"],
        )
        .update(
            stripe_payment_intent_id=payment_intent_id,
            **changes,
            **_CLEARED_SEND,
            modified=timezone.now(),
        )
    )


def _begin_send(
    *,
    user: "AbstractBaseUser",
    attempt_id: uuid.UUID | str,
    stripe_customer_id: str,
    payment_method: Any,
    amount_cents: int,
    currency: str,
) -> "AbstractCardHold | None":
    """The attempt's ``pending`` row, written and committed before its PaymentIntent is
    created, so the create's key, amount and first send (``placement_sent_at``) are on
    record and the PaymentIntent's metadata can name the row (``card_hold_id``). A retry
    of the attempt gets the same row, so it sends the same metadata. ``None`` when a
    concurrent pass of the attempt took it in between: retry."""
    CardHold = _holds()
    rows = CardHold.objects.filter(
        customer=user,
        attempt_id=attempt_id,
        status=CardHold.Status.PENDING,
        target_document__isnull=True,
        stripe_setup_intent_id__isnull=True,
    )
    hold = rows.first()
    if hold is not None:
        return hold
    now = timezone.now()
    try:
        with transaction.atomic():
            return CardHold.objects.create(
                customer=user,
                stripe_customer_id=stripe_customer_id or "",
                attempt_id=attempt_id,
                currency=currency,
                **_card_fields(card_of(payment_method)),
                estimated_amount_cents=amount_cents,
                buffer_percent=0,
                amount_cents=amount_cents,
                placement_key=idempotency_key(user, attempt_id),
                placement_amount_cents=amount_cents,
                placement_sent_at=now,
            )
    except IntegrityError:
        # The key's unique constraint: a concurrent pass of this attempt wrote it.
        return rows.first()


def _send_is_stale(hold: "AbstractCardHold") -> bool:
    """A create with no usable answer, first sent longer ago than Stripe surely keeps its
    key (:data:`PLACEMENT_KEY_TTL`): never replayed, reconciled instead."""
    return (
        bool(hold.placement_key)
        and hold.placement_sent_at is not None
        and hold.placement_sent_at < timezone.now() - PLACEMENT_KEY_TTL
    )


def _close_send(card_hold_id: int) -> None:
    """The create of an on-session row was refused for good, or reconciled: the row is
    released (abandoned, confirmed: it carries no PaymentIntent), so its attempt answers
    ``declined`` and the client starts a new one."""
    CardHold = _holds()
    now = timezone.now()
    if (
        _sending(CardHold)
        .filter(pk=card_hold_id)
        .update(
            status=CardHold.Status.RELEASED,
            release_reason=CardHold.ReleaseReason.ABANDONED,
            release_confirmed_at=now,
            **_CLEARED_SEND,
            modified=now,
        )
    ):
        send_on_commit(card_hold_released, hold_id=card_hold_id)


def record_pending_setup(
    *,
    user: "AbstractBaseUser",
    attempt_id: uuid.UUID | str,
    stripe_customer_id: str,
    setup_intent: Any,
    payment_method: Any = None,
    currency: str = "usd",
) -> "AbstractCardHold":
    """The hold row of ``setup_intent`` (a card saved for a scheduled hold), created
    ``pending`` if it doesn't exist yet, like :func:`record_pending_hold`. Nothing is
    authorized, so the amounts stay zero until the hold is linked and scheduled."""
    card = card_of(stripe_field(setup_intent, "payment_method") or payment_method)
    hold, _created = _holds().objects.get_or_create(
        stripe_setup_intent_id=stripe_id(setup_intent),
        defaults={
            "customer": user,
            "stripe_customer_id": stripe_customer_id or "",
            "attempt_id": attempt_id,
            "currency": currency,
            **_card_fields(card),
            "estimated_amount_cents": 0,
            "buffer_percent": 0,
            "amount_cents": 0,
        },
    )
    return hold


def abandon_setup(setup_intent_id: str | None) -> None:
    """Release a hold row that saved a card but never got a target. Nothing is held in
    Stripe (a SetupIntent authorizes nothing), so no Stripe call follows; a linked hold
    is never touched."""
    if not setup_intent_id:
        return
    CardHold = _holds()
    changed = CardHold.objects.filter(
        stripe_setup_intent_id=setup_intent_id,
        target_document__isnull=True,
        status=CardHold.Status.PENDING,
    ).update(
        status=CardHold.Status.RELEASED,
        release_reason=CardHold.ReleaseReason.ABANDONED,
        release_confirmed_at=timezone.now(),
        modified=timezone.now(),
    )
    if changed:
        hold_id = CardHold.objects.filter(stripe_setup_intent_id=setup_intent_id).values_list(
            "pk", flat=True
        )[0]
        send_on_commit(card_hold_released, hold_id=hold_id)


def release_on_commit(
    card_hold_id: int, *, claimed: bool = False, payment_intent_id: str | None = None
) -> None:
    """Once the current transaction commits, release the hold through the task.

    ``claimed``: the caller already marked the unlinked hold ``released`` under its lock,
    so only the Stripe cancel is left. ``payment_intent_id`` pins the release to that
    authorization, so a row re-armed meanwhile never has its new PaymentIntent cancelled.
    The callback is robust: if the broker refuses the task, the commit stands, and the
    sweep re-drives the release (an open hold on a cancelled target, or a ``released``
    hold whose cancel Stripe hasn't confirmed).
    """
    from ..tasks import release_card_hold

    transaction.on_commit(
        lambda: release_card_hold.delay(
            card_hold_id, claimed=claimed, payment_intent_id=payment_intent_id
        ),
        robust=True,
    )


def abandon_hold(
    payment_intent_id: str | None,
    *,
    user: "AbstractBaseUser | None" = None,
    attempt_id: uuid.UUID | str | None = None,
    stripe_customer_id: str = "",
    payment_intent: Any = None,
    payment_method: Any = None,
) -> None:
    """Release a hold that never got a target, and cancel its PaymentIntent.

    A linked hold is never touched. With no hold row (the create failed before it was
    recorded) a ``released`` row is written when the user and attempt are known, so a
    replay of that PaymentIntent's creation can never be placed (only ``pending`` holds
    are linked), and so the sweep can re-drive its cancel; the PaymentIntent is then
    cancelled through the task. With neither row nor user it is cancelled directly, once.
    """
    if not payment_intent_id:
        return
    CardHold = _holds()
    with transaction.atomic():
        hold = (
            CardHold.objects.select_for_update()
            .filter(stripe_payment_intent_id=payment_intent_id)
            .first()
        )
        if hold is not None and hold.target_document_id is not None:
            return
        if hold is not None:
            if hold.status in CardHold.OPEN_STATUSES:
                hold.status = CardHold.Status.RELEASED
                hold.release_reason = CardHold.ReleaseReason.ABANDONED
                hold.save(update_fields=["status", "release_reason", "modified"])
                send_on_commit(card_hold_released, hold_id=hold.pk)
            release_on_commit(hold.pk, claimed=True, payment_intent_id=payment_intent_id)
            return
        if user is not None and attempt_id is not None:
            try:
                with transaction.atomic():
                    hold = CardHold.objects.create(
                        stripe_payment_intent_id=payment_intent_id,
                        status=CardHold.Status.RELEASED,
                        release_reason=CardHold.ReleaseReason.ABANDONED,
                        **_intent_fields(
                            user=user,
                            attempt_id=attempt_id,
                            stripe_customer_id=stripe_customer_id,
                            payment_intent=payment_intent,
                            payment_method=payment_method,
                        ),
                    )
            except Exception:
                logger.exception(
                    "Could not record released PaymentIntent %s; cancelling it anyway",
                    payment_intent_id,
                )
            else:
                release_on_commit(hold.pk, claimed=True, payment_intent_id=payment_intent_id)
                return
        transaction.on_commit(lambda: cancel_payment_intent_quietly(payment_intent_id), robust=True)

"""Writing a hold's state: released, captured, payment status, fees and strays."""

import datetime
from typing import TYPE_CHECKING, Any

import stripe
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from ..signals import (
    card_hold_released,
    payment_status_changed,
    send_on_commit,
)
from ..utils import (
    stripe_field,
)

if TYPE_CHECKING:
    from ..models import AbstractCardHold
from .base import (
    CAPTURE_CLAIM_TIMEOUT,
    _holds,
    logger,
)
from .pending import (
    release_on_commit,
)
from .stripe_api import (
    _fee_of,
    retrieve_payment_intent,
)


def _set_released(
    card_hold_id: int, reason: str = "", *, charge_key: str = "", **filters: Any
) -> bool:
    """Mark the hold ``released`` (for ``reason``) if it is still open (and matches
    ``filters``); whether this call changed it. ``charge_key`` claims the charge that
    follows in the same statement (see :func:`_charge_once`)."""
    CardHold = _holds()
    changes: dict[str, Any] = {
        "status": CardHold.Status.RELEASED,
        "release_reason": reason,
        "modified": timezone.now(),
    }
    if charge_key:
        changes.update(charge_key=charge_key, charge_claimed_at=changes["modified"])
    changed = bool(
        CardHold.objects.filter(
            pk=card_hold_id, status__in=CardHold.OPEN_STATUSES, **filters
        ).update(**changes)
    )
    if changed:
        send_on_commit(card_hold_released, hold_id=card_hold_id)
    return changed


def _release_scheduled(card_hold_id: int, reason: str, *, charge_key: str = "") -> bool:
    """Mark a ``scheduled`` (or ``saved``) hold ``released`` (and confirmed: nothing is
    held in Stripe), unless its placement is under way (``placement_key``, an off-session
    create whose outcome isn't settled yet). Whether this call changed it. No Stripe
    call. ``charge_key`` claims the charge that follows in the same statement."""
    CardHold = _holds()
    now = timezone.now()
    changes: dict[str, Any] = {
        "status": CardHold.Status.RELEASED,
        "release_reason": reason,
        "release_confirmed_at": now,
        "modified": now,
    }
    if charge_key:
        changes.update(charge_key=charge_key, charge_claimed_at=now)
    changed = bool(
        CardHold.objects.filter(
            pk=card_hold_id,
            status__in=CardHold.UNPLACED_STATUSES,
            placement_key="",
            charge_key="",
        ).update(**changes)
    )
    if changed:
        send_on_commit(card_hold_released, hold_id=card_hold_id)
    return changed


def _scoped(payment_intent_id: str | None) -> dict[str, Any]:
    return {"stripe_payment_intent_id": payment_intent_id} if payment_intent_id else {}


def mark_released(
    card_hold_id: int,
    payment_intent_id: str | None = None,
    *,
    confirmed: bool = False,
    reason: str = "",
    charge_key: str = "",
) -> bool:
    """Mark the hold ``released`` if it is still open (and, given ``payment_intent_id``,
    still on that authorization); whether this call changed its status.

    ``confirmed``: Stripe confirmed the cancel (or the authorization lapsed), so the
    sweep stops re-driving it; also applied to a hold already ``released``. ``reason``
    (a ``ReleaseReason``) is recorded only with the change of status: a hold released
    ``for_charge`` is never re-armed.
    """
    changed = _set_released(
        card_hold_id, reason, charge_key=charge_key, **_scoped(payment_intent_id)
    )
    if confirmed:
        CardHold = _holds()
        CardHold.objects.filter(
            pk=card_hold_id,
            status=CardHold.Status.RELEASED,
            release_confirmed_at__isnull=True,
            **_scoped(payment_intent_id),
        ).update(release_confirmed_at=timezone.now(), release_requested_at=None)
    return changed


def claim_orphan(card_hold_id: int) -> bool:
    """Atomically mark an unlinked hold released, if it still is one.

    Fails when the hold was linked or closed meanwhile, so a sweep racing a late second
    pass never cancels a placed target's hold.
    """
    return _set_released(
        card_hold_id, _holds().ReleaseReason.ABANDONED, target_document__isnull=True
    )


def mark_captured(
    card_hold_id: int,
    *,
    amount_cents: int | None = None,
    payment_intent_id: str | None = None,
) -> bool:
    """Mark the hold ``captured``, whatever its status: Stripe says it happened. Records
    the amount captured and when. Whether this call changed it.

    The target is then ``paid`` when the amount captured is the one the last
    :func:`capture` asked for (``requested_amount_cents``); it stays ``unpaid`` while the
    difference planned above it (``difference_amount_cents``) is still due, and is paid
    once that is charged too. Any other amount (a capture sent for one amount, answered
    after a later call asked for another) stays ``unpaid`` and is logged as an error, for
    someone to settle by hand. With no amount asked for on record, it is ``paid`` unless
    a difference is planned; with one asked for, it waits for the amount captured.

    A hold recorded ``captured`` without its amount (Stripe couldn't be read) gets it
    filled in by the first call that knows it, then is evaluated as above."""
    CardHold = _holds()
    scoped = _scoped(payment_intent_id)
    changed = bool(
        CardHold.objects.filter(pk=card_hold_id, **scoped)
        .exclude(status=CardHold.Status.CAPTURED)
        .update(
            status=CardHold.Status.CAPTURED,
            captured_amount_cents=amount_cents,
            captured_at=timezone.now(),
            release_requested_at=None,
            modified=timezone.now(),
        )
    )
    if not changed and amount_cents is not None:
        changed = bool(
            CardHold.objects.filter(
                pk=card_hold_id,
                status=CardHold.Status.CAPTURED,
                captured_amount_cents__isnull=True,
                **scoped,
            ).update(captured_amount_cents=amount_cents, modified=timezone.now())
        )
    row = (
        CardHold.objects.filter(pk=card_hold_id, status=CardHold.Status.CAPTURED, **scoped)
        .values_list("captured_amount_cents", "requested_amount_cents", "difference_amount_cents")
        .first()
    )
    if row is None:
        return changed
    captured, requested, planned = row
    if requested is None:
        if planned is None:
            _set_payment_status(
                card_hold_id,
                CardHold.PaymentStatus.PAID,
                (CardHold.PaymentStatus.UNPAID,),
                q=Q(
                    difference_amount_cents__isnull=True,
                    requested_amount_cents__isnull=True,
                    **scoped,
                ),
            )
        return changed
    if captured is None:
        # An amount was asked for: never ``paid`` before the amount taken is known (the
        # sweep reads it from Stripe, see ``record_card_hold_capture``).
        return changed
    if planned is not None and captured + planned == requested:
        return changed  # paid once the difference is charged
    if captured == requested:
        # Captured for what was asked: a difference an earlier call planned isn't due.
        _set_payment_status(
            card_hold_id,
            CardHold.PaymentStatus.PAID,
            (CardHold.PaymentStatus.UNPAID,),
            q=Q(captured_amount_cents=captured, requested_amount_cents=requested, **scoped),
            difference_amount_cents=None,
        )
        return changed
    logger.error(
        "Card hold %s was captured for %s, but the last capture() asked for %s (%s planned on"
        " top); not marked paid. Check Stripe and settle it by hand.",
        card_hold_id,
        captured,
        requested,
        planned,
    )
    return changed


def _set_payment_status(
    card_hold_id: int,
    payment_status: str,
    previous: tuple[str, ...],
    *,
    q: Q | None = None,
    **changes: Any,
) -> bool:
    """Move the hold's ``payment_status`` to ``payment_status`` from one of ``previous``
    (and matching ``q``), writing ``changes`` in the same conditional UPDATE; whether it
    changed. Each change sends ``payment_status_changed`` once, after the commit."""
    CardHold = _holds()
    rows = CardHold.objects.filter(pk=card_hold_id)
    if q is not None:
        rows = rows.filter(q)
    for before in previous:
        if rows.filter(payment_status=before).update(
            payment_status=payment_status, modified=timezone.now(), **changes
        ):
            hold = CardHold.objects.select_related("target_document").get(pk=card_hold_id)
            send_on_commit(
                payment_status_changed,
                hold=hold,
                target=hold.target,
                previous=before,
                payment_status=payment_status,
            )
            return True
    return False


def mark_release_in_flight(card_hold_id: int) -> None:
    """Stamp that a release task is working on the hold (the sweep skips it a while)."""
    _holds().objects.filter(pk=card_hold_id).update(release_requested_at=timezone.now())


def clear_release_in_flight(card_hold_id: int) -> None:
    """The release task is done with the hold, whatever happened: the sweep may retry."""
    _holds().objects.filter(pk=card_hold_id).update(release_requested_at=None)


def _expired(hold: "AbstractCardHold") -> bool:
    return hold.expires_at is not None and hold.expires_at <= timezone.now()


def _amount_received(payment_intent: Any) -> int | None:
    received = stripe_field(payment_intent, "amount_received")
    return received or stripe_field(payment_intent, "amount")


def _record_capture_from_stripe(card_hold_id: int, payment_intent_id: str) -> Any:
    """Stripe says the PaymentIntent was captured: mark the hold captured, with the
    amount Stripe received when it can be read. Returns the PaymentIntent, or ``None``."""
    try:
        intent = retrieve_payment_intent(payment_intent_id)
    except stripe.StripeError:
        logger.warning("Could not read captured PaymentIntent %s", payment_intent_id)
        intent = None
    mark_captured(
        card_hold_id,
        amount_cents=_amount_received(intent) if intent is not None else None,
        payment_intent_id=payment_intent_id,
    )
    logger.warning(
        "Card hold %s: PaymentIntent %s was captured, not released",
        card_hold_id,
        payment_intent_id,
    )
    return intent


def record_captured_amount(card_hold_id: int) -> bool:
    """Fill in the amount of a hold recorded ``captured`` without it (Stripe couldn't be
    read then): read its PaymentIntent, with no lock held, and record what Stripe
    received (:func:`mark_captured`, which then settles ``payment_status``). Queued by
    the sweep. Whether it was filled in; Stripe's errors propagate."""
    CardHold = _holds()
    payment_intent_id = (
        CardHold.objects.filter(
            pk=card_hold_id,
            status=CardHold.Status.CAPTURED,
            captured_amount_cents__isnull=True,
            stripe_payment_intent_id__isnull=False,
        )
        .values_list("stripe_payment_intent_id", flat=True)
        .first()
    )
    if payment_intent_id is None:
        return False
    intent = retrieve_payment_intent(payment_intent_id)
    amount = _amount_received(intent)
    if stripe_field(intent, "status") != "succeeded" or amount is None:
        logger.error(
            "Card hold %s is recorded captured, but Stripe says PaymentIntent %s is %s;"
            " its amount isn't filled in. Check Stripe.",
            card_hold_id,
            payment_intent_id,
            stripe_field(intent, "status"),
        )
        return False
    return mark_captured(card_hold_id, amount_cents=amount, payment_intent_id=payment_intent_id)


def _claim_capture(card_hold_id: int) -> datetime.datetime | None:
    """Claim the hold for one capture call (a conditional UPDATE, committed at once);
    the claim's timestamp, or ``None`` when another live call holds it (or no row)."""
    now = timezone.now()
    claimed = (
        _holds()
        .objects.filter(pk=card_hold_id)
        .filter(
            Q(capture_claimed_at__isnull=True)
            | Q(capture_claimed_at__lt=now - CAPTURE_CLAIM_TIMEOUT)
        )
        .update(capture_claimed_at=now)
    )
    return now if claimed else None


def _release_capture_claim(card_hold_id: int, claimed_at: datetime.datetime) -> None:
    _holds().objects.filter(pk=card_hold_id, capture_claimed_at=claimed_at).update(
        capture_claimed_at=None
    )


def _store_fee(card_hold_id: int, field: str, payment_intent: Any) -> bool:
    """Record the fee of ``payment_intent`` in ``field`` if it is known and not recorded
    yet; whether it was."""
    fee, currency = _fee_of(payment_intent)
    if fee is None:
        return False
    changes: dict[str, Any] = {field: fee}
    if currency:
        changes["fee_currency"] = currency
    return bool(
        _holds().objects.filter(pk=card_hold_id, **{f"{field}__isnull": True}).update(**changes)
    )


def _forget_stray(card_hold_id: int, payment_intent_id: str) -> None:
    """Stripe confirmed a stray authorization is gone: stop re-driving its cancel."""
    with transaction.atomic():
        hold = _holds().objects.select_for_update().filter(pk=card_hold_id).first()
        strays = list(hold.stray_payment_intent_ids or []) if hold is not None else []
        if payment_intent_id in strays:
            strays.remove(payment_intent_id)
            hold.stray_payment_intent_ids = strays
            hold.save(update_fields=["stray_payment_intent_ids", "modified"])


def _track_stray(hold: "AbstractCardHold", payment_intent_id: str) -> None:
    """Under the hold's lock: record an authorization the hold doesn't carry and cancel
    it once this commits (the release task, pinned to it). The sweep re-drives the cancel
    until Stripe confirms it."""
    logger.warning(
        "Card hold %s: PaymentIntent %s isn't its own; cancelling it", hold.pk, payment_intent_id
    )
    hold.stray_payment_intent_ids = [*(hold.stray_payment_intent_ids or []), payment_intent_id]
    hold.save(update_fields=["stray_payment_intent_ids", "modified"])
    release_on_commit(hold.pk, claimed=True, payment_intent_id=payment_intent_id)

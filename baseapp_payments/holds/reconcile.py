"""Reconciling holds with Stripe: webhooks, lookups and placements left unanswered."""

from typing import TYPE_CHECKING, Any

import stripe
from django.db import transaction
from django.db.models import Model, Q
from django.utils import timezone

from ..hold_targets import (
    HoldTarget,
)
from ..signals import (
    card_hold_released,
    send_on_commit,
)
from ..utils import (
    stripe_field,
    stripe_id,
)

if TYPE_CHECKING:
    from ..models import AbstractCardHold
from .base import (
    PLACEMENT_CLAIM_TIMEOUT,
    PLACEMENT_KEY_TTL,
    PlacementResult,
    PlacementStatus,
    _holds,
    _placement_failure,
    logger,
)
from .difference import (
    _apply_difference,
)
from .pending import (
    _CLEARED_SEND,
    _close_send,
    _sending,
    release_on_commit,
)
from .settlement import (
    _CLEARED_PLACEMENT,
    _PlacementClaim,
    _settle_locked,
)
from .state import (
    _amount_received,
    _forget_stray,
    _track_stray,
    mark_captured,
    mark_released,
)
from .stripe_api import (
    _CANCELLABLE_STATUSES,
    _is_difference,
    _lookup,
    _metadata_hold_id,
    retrieve_payment_intent,
)
from .targets import (
    _lock_target_and_hold,
    _registered,
)


def _placement_outstanding(hold: "AbstractCardHold", payment_intent: Any) -> bool:
    """Whether ``payment_intent`` can be the answer to the scheduled hold's placement in
    flight: its key unsettled, and the amount and currency it was sent with. Never one
    the row held before (a retried hold's failed placement, say): an old answer must not
    settle the new attempt."""
    return (
        hold.status == type(hold).Status.SCHEDULED
        and bool(hold.placement_key)
        and stripe_id(payment_intent) not in (hold.previous_payment_intent_ids or [])
        and stripe_field(payment_intent, "amount") == hold.placement_amount_cents
        # Stripe answers in lowercase; a row saved as "USD" is the same currency.
        and (stripe_field(payment_intent, "currency") or "").lower() == hold.currency.lower()
    )


def _send_outstanding(hold: "AbstractCardHold", payment_intent: Any) -> bool:
    """Whether ``payment_intent`` can be the answer to the on-session create in flight
    for this row (:func:`_begin_send`)."""
    return (
        hold.status == type(hold).Status.PENDING
        and hold.target_document_id is None
        and hold.stripe_payment_intent_id is None
        and bool(hold.placement_key)
        and str(stripe_field(stripe_field(payment_intent, "metadata"), "attempt_id"))
        == str(hold.attempt_id)
    )


def _apply_payment_intent(
    hold: "AbstractCardHold", target: Model | None, adapter: HoldTarget | None, payment_intent: Any
) -> str:
    """Under the target's lock, then the hold's: record what Stripe says of a
    PaymentIntent naming this hold, read live. Idempotent and order-free; no Stripe call
    (cancels run after the commit). Returns what it did:

    - ``current``: the hold's own PaymentIntent, nothing to record; ``confirmed`` when it
      confirms the hold's release (``canceled``); ``captured`` (``succeeded``,
      :func:`mark_captured`);
    - ``settled``: the answer of the scheduled hold's placement in flight, recorded as
      the placement records it (:func:`_settle_locked`: authorized, released for a target
      that can't take it, or failed for a decline);
    - ``recorded``: the answer of an on-session create in flight, recorded on its row as
      :func:`record_pending_hold` does (the client's retry carries on with it);
      ``declined`` for a decline;
    - ``recorded`` / ``declined`` / ``current``: the difference charged above a captured
      hold (``metadata['kind']`` ``difference``), recorded by :func:`_apply_difference`;
      a payment, never a stray;
    - ``stray``: any other authorization: cancelled and tracked until confirmed;
    - ``ignored``: nothing to do (another customer's, a decline that isn't the
      outstanding one, a stray already gone).
    """
    CardHold = type(hold)
    payment_intent_id = stripe_id(payment_intent)
    status = stripe_field(payment_intent, "status")
    if stripe_id(stripe_field(payment_intent, "customer")) != hold.stripe_customer_id:
        logger.warning(
            "PaymentIntent %s names card hold %s but not its customer; ignored",
            payment_intent_id,
            hold.pk,
        )
        return "ignored"
    if _is_difference(payment_intent):
        return _apply_difference(hold, payment_intent)
    if payment_intent_id == hold.stripe_payment_intent_id:
        if status == "succeeded":
            mark_captured(
                hold.pk,
                amount_cents=_amount_received(payment_intent),
                payment_intent_id=payment_intent_id,
            )
            return "captured"
        if (
            status == "canceled"
            and hold.status == CardHold.Status.RELEASED
            and hold.release_confirmed_at is None
        ):
            mark_released(hold.pk, payment_intent_id, confirmed=True)
            return "confirmed"
        return "current"
    strays = hold.stray_payment_intent_ids or []
    if payment_intent_id in strays:
        if status in _CANCELLABLE_STATUSES:
            return "stray"  # its cancel is under way, or re-driven by the sweep
        _forget_stray(hold.pk, payment_intent_id)
        return "confirmed"
    if status in _CANCELLABLE_STATUSES | {"requires_payment_method"}:
        if _placement_outstanding(hold, payment_intent):
            _settle_locked(
                hold,
                target,
                adapter,
                payment_intent,
                payment_intent_id,
                _placement_failure(payment_intent, None),
            )
            return "settled"
        if _send_outstanding(hold, payment_intent):
            return _record_send(hold, payment_intent)
    if status in _CANCELLABLE_STATUSES:
        _track_stray(hold, payment_intent_id)
        return "stray"
    if status == "succeeded":
        logger.error(
            "Card hold %s: PaymentIntent %s, which it doesn't carry, was captured; check Stripe",
            hold.pk,
            payment_intent_id,
        )
    return "ignored"


def _record_send(hold: "AbstractCardHold", payment_intent: Any) -> str:
    """Record an on-session create's PaymentIntent on its row (under the row's lock). A
    decline releases the row with it, as the first pass would (``abandoned``)."""
    CardHold = type(hold)
    payment_intent_id = stripe_id(payment_intent)
    amount = stripe_field(payment_intent, "amount") or hold.amount_cents
    hold.stripe_payment_intent_id = payment_intent_id
    hold.estimated_amount_cents = hold.amount_cents = amount
    for field, value in _CLEARED_SEND.items():
        setattr(hold, field, value)
    if stripe_field(payment_intent, "status") != "requires_payment_method":
        hold.save()
        return "recorded"
    hold.status = CardHold.Status.RELEASED
    hold.release_reason = CardHold.ReleaseReason.ABANDONED
    hold.save()
    send_on_commit(card_hold_released, hold_id=hold.pk)
    release_on_commit(hold.pk, claimed=True, payment_intent_id=payment_intent_id)
    return "declined"


def _locked_for(
    seen: "AbstractCardHold",
) -> tuple[bool, HoldTarget | None]:
    """Whether ``seen`` may be locked here, and its target's adapter (``None``: unlinked,
    or its target model isn't registered; a linked hold of an unregistered model is left
    alone)."""
    if seen.target_document_id is None:
        return True, None
    registered = _registered(seen)
    return registered is not None, registered[1] if registered is not None else None


def reconcile_payment_intent(card_hold_id: int, payment_intent_id: str) -> str:
    """Record what a PaymentIntent naming ``card_hold_id`` is now (the
    ``reconcile_card_hold`` task, queued by the Stripe webhook).

    The PaymentIntent is read from Stripe first, with no lock held, so the event's
    order, age and repeats don't matter: only its live state is recorded
    (:func:`_apply_payment_intent`). Its row is the one carrying it, else
    ``card_hold_id``, locked after its target. Stripe's transient errors propagate.
    """
    try:
        payment_intent = retrieve_payment_intent(payment_intent_id)
    except stripe.InvalidRequestError:
        logger.warning("Could not read PaymentIntent %s", payment_intent_id, exc_info=True)
        return "ignored"
    if _metadata_hold_id(payment_intent) != str(card_hold_id):
        return "ignored"
    rows = _holds().objects.select_related("target_document")
    for _lookup_pass in ("first", "after the row changed"):
        seen = (
            rows.filter(stripe_payment_intent_id=payment_intent_id).first()
            or rows.filter(pk=card_hold_id).first()
        )
        if seen is None:
            logger.warning(
                "PaymentIntent %s names card hold %s, which doesn't exist",
                payment_intent_id,
                card_hold_id,
            )
            return "ignored"
        lockable, adapter = _locked_for(seen)
        if not lockable:
            return "ignored"
        with transaction.atomic():
            target, hold = _lock_target_and_hold(seen, adapter)
            moved = (
                hold is None
                or seen.stripe_payment_intent_id == payment_intent_id
                and hold.stripe_payment_intent_id != payment_intent_id
            )
            if not moved:
                return _apply_payment_intent(hold, target, adapter, payment_intent)
    return "ignored"


def _apply_found(
    hold: "AbstractCardHold", target: Model | None, adapter: HoldTarget | None, found: list[Any]
) -> None:
    """:func:`_apply_payment_intent` for each PaymentIntent a lookup found, skipping any
    another row carries (that row's own flows settle it)."""
    ids = [stripe_id(payment_intent) for payment_intent in found]
    elsewhere = set(
        type(hold)
        .objects.filter(stripe_payment_intent_id__in=ids)
        .exclude(pk=hold.pk)
        .values_list("stripe_payment_intent_id", flat=True)
    )
    for payment_intent in found:
        if stripe_id(payment_intent) not in elsewhere:
            _apply_payment_intent(hold, target, adapter, payment_intent)


def _reconcile_placement(claim: _PlacementClaim) -> PlacementResult:
    """A scheduled hold's placement got no usable answer for :data:`PLACEMENT_KEY_TTL`:
    never replayed blind. Its authorizations are looked up in Stripe (no lock held), then,
    under the locks, the one answering it is recorded as the placement would record it,
    and any other cancelled (:func:`_apply_payment_intent`). With none found, the key is
    rotated (``placement_generation``) and the hold left ``scheduled`` with no key, for
    the next sweep to place afresh (``in_progress``)."""
    CardHold = _holds()
    seen = claim.hold
    try:
        found = _lookup(seen)
    except stripe.StripeError:
        logger.warning("Could not look up card hold %s in Stripe", seen.pk, exc_info=True)
        CardHold.objects.filter(pk=seen.pk, placement_claimed_at=claim.claimed_at).update(
            placement_claimed_at=None
        )
        return PlacementResult(PlacementStatus.IN_PROGRESS, hold=seen)
    with transaction.atomic():
        target, hold = _lock_target_and_hold(
            seen, claim.adapter, status=CardHold.Status.SCHEDULED, placement_key=seen.placement_key
        )
        if hold is None:
            return PlacementResult(PlacementStatus.IN_PROGRESS)
        _apply_found(hold, target, claim.adapter, found)
        hold.refresh_from_db()
        if hold.status == CardHold.Status.SCHEDULED and hold.placement_key == seen.placement_key:
            logger.warning(
                "Card hold %s: nothing in Stripe answers placement %s; placing afresh",
                hold.pk,
                seen.placement_key,
            )
            hold.placement_generation += 1
            hold.placement_claimed_at = None
            for field, value in _CLEARED_PLACEMENT.items():
                setattr(hold, field, value)
            hold.save()
            return PlacementResult(PlacementStatus.IN_PROGRESS, target=target, hold=hold)
    if hold.status == CardHold.Status.AUTHORIZED:
        return PlacementResult(PlacementStatus.PLACED, target=target, hold=hold)
    if hold.status == CardHold.Status.FAILED:
        return PlacementResult(PlacementStatus.DECLINED, target=target, hold=hold)
    return PlacementResult(PlacementStatus.REFUSED, target=target, hold=hold)


def reconcile_stale_send(card_hold_id: int) -> bool:
    """An on-session create with no usable answer for :data:`PLACEMENT_KEY_TTL` (the
    ``reconcile_card_hold`` task, queued by the sweep). Its attempt answers
    ``in_progress`` meanwhile and is never replayed. The row is claimed (a conditional
    UPDATE, committed before Stripe is called), its authorizations looked up, and then,
    under its lock, it is closed (``released``, ``abandoned``), so the attempt answers
    ``declined`` and the client starts a new one; whatever the lookup found is cancelled
    and tracked until Stripe confirms it. Whether it closed the row."""
    CardHold = _holds()
    now = timezone.now()
    stale = _sending(CardHold).filter(
        pk=card_hold_id, placement_sent_at__lt=now - PLACEMENT_KEY_TTL
    )
    if not stale.filter(
        Q(placement_claimed_at__isnull=True)
        | Q(placement_claimed_at__lt=now - PLACEMENT_CLAIM_TIMEOUT)
    ).update(placement_claimed_at=now):
        return False
    hold = CardHold.objects.get(pk=card_hold_id)
    try:
        found = _lookup(hold)
    except stripe.StripeError:
        logger.warning("Could not look up card hold %s in Stripe", hold.pk, exc_info=True)
        stale.filter(placement_claimed_at=now).update(placement_claimed_at=None)
        return False
    with transaction.atomic():
        hold = stale.select_for_update().filter(placement_claimed_at=now).first()
        if hold is None:
            return False
        _close_send(hold.pk)
        hold.refresh_from_db()
        _apply_found(hold, None, None, found)
    logger.warning(
        "Card hold %s: its on-session create was reconciled (%s found); attempt closed",
        card_hold_id,
        len(found),
    )
    return True
